"""The LLM client: ordered chain, health skip, breaker, one jittered retry, schema validation.

It never sees document text in logs: only model name, outcome, latency, tokens and USD are logged.
Verification (is the claim supported by the context) is the caller's job and is passed as `verify`.
"""

import asyncio
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

import structlog
from pydantic import ValidationError

from rag_platform.llm.breaker import CircuitBreaker
from rag_platform.llm.config import ChainConfig, ModelSpec
from rag_platform.llm.provider import (
    LLMProvider,
    Message,
    ProviderError,
    ProviderPermanent,
    ProviderReply,
    ProviderTimeout,
    ProviderTransient,
    ProviderUnreachable,
    schema_for_output,
)
from rag_platform.llm.schemas import Claim, GenerationOutput

log = structlog.get_logger("llm")

Outcome = Literal[
    "ok",
    "timeout",
    "schema_invalid",
    "verify_failed",
    "breaker_open",
    "unreachable",
    "error",
    "budget_exhausted",
]
MIN_ATTEMPT_S = 1.0  # a model is not tried with less than this left of the request budget
Verifier = Callable[[GenerationOutput], bool]


@dataclass(frozen=True)
class Attempt:
    model: str
    outcome: Outcome
    latency_ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    usd: float = 0.0


@dataclass
class LLMResult:
    output: GenerationOutput | None
    served_model: str | None  # None: chain exhausted, caller falls to fake-extractive
    attempts: list[Attempt] = field(default_factory=list)


class BudgetExhausted(ProviderError):
    """The request budget, not the model's own timeout, ended the call (not a model fault)."""


_KNOWN_FIELDS = frozenset(GenerationOutput.model_fields) | frozenset(Claim.model_fields)


def _error_summary(exc: ValidationError) -> str:
    """Known field paths and error types only; model-controlled key names are masked."""

    def part(p: str | int) -> str:
        return str(p) if isinstance(p, int) or p in _KNOWN_FIELDS else "<unknown_key>"

    return "; ".join(
        f"{'.'.join(part(p) for p in e['loc']) or 'root'}: {e['type']}" for e in exc.errors()[:5]
    )


class LLMClient:
    def __init__(
        self,
        config: ChainConfig,
        provider: LLMProvider,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        total_budget_s: float = 0.0,
    ) -> None:
        self._total_budget_s = max(0.0, total_budget_s)  # 0 = no total budget
        self._config = config
        self._provider = provider
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.Random()  # noqa: S311 - jitter, not security
        self._breakers = {
            m.name: CircuitBreaker(
                failure_threshold=config.breaker_failures,
                reset_after_s=config.breaker_reset_s,
                clock=clock,
            )
            for m in config.models
        }
        self._health: dict[str, tuple[bool, float]] = {}
        self._schema = schema_for_output()

    @property
    def chain(self) -> ChainConfig:
        return self._config

    def breaker(self, name: str) -> CircuitBreaker:
        return self._breakers[name]

    async def check_health(self, spec: ModelSpec, *, force: bool = False) -> bool:
        cached = self._health.get(spec.name)
        now = self._clock()
        if cached and not force and now - cached[1] < self._config.health_ttl_s:
            return cached[0]
        ok = await self._provider.health(spec)
        self._health[spec.name] = (ok, now)
        return ok

    async def health_report(self) -> dict[str, bool]:
        return {
            m.name: await self.check_health(m, force=True) for m in self._config.enabled_models()
        }

    async def generate(
        self, messages: Sequence[Message], *, verify: Verifier | None = None
    ) -> LLMResult:
        """Walk enabled LLM models in order; return the first output that validates and verifies."""
        attempts: list[Attempt] = []
        deadline = self._clock() + self._total_budget_s if self._total_budget_s else None
        for spec in self._config.enabled_models():
            if spec.kind != "ollama":
                continue  # fake-extractive is handled by the caller after the chain ends
            if deadline is not None and deadline - self._clock() < MIN_ATTEMPT_S:
                # the request budget is spent: stop walking the chain, caller degrades
                attempt = self._attempt(spec, self._clock(), "budget_exhausted")
                attempts.append(attempt)
                self._record(attempt)
                break
            output, attempt = await self._try_model(spec, messages, deadline)
            if output is not None and verify is not None and not verify(output):
                attempt = replace(attempt, outcome="verify_failed")
                output = None
            attempts.append(attempt)
            self._record(attempt)
            if output is not None:
                return LLMResult(output=output, served_model=spec.name, attempts=attempts)
            if attempt.outcome == "budget_exhausted":
                break  # the budget ended this call; no further model gets a try
        return LLMResult(output=None, served_model=None, attempts=attempts)

    def _usd(self, spec: ModelSpec, tin: int, tout: int) -> float:
        return round(tin / 1000 * spec.usd_per_1k_in + tout / 1000 * spec.usd_per_1k_out, 6)

    async def _try_model(
        self, spec: ModelSpec, messages: Sequence[Message], deadline: float | None = None
    ) -> tuple[GenerationOutput | None, Attempt]:
        started = self._clock()
        breaker = self._breakers[spec.name]
        if not breaker.allow():
            return None, self._attempt(spec, started, "breaker_open")
        try:
            return await self._admitted(spec, messages, started, deadline)
        finally:
            # A half-open probe that ended without a breaker outcome (4xx, cancellation)
            # must free its slot, or the breaker would stay stuck. No-op after record_*.
            breaker.release()

    def _attempt(
        self, spec: ModelSpec, started: float, outcome: Outcome, tin: int = 0, tout: int = 0
    ) -> Attempt:
        return Attempt(
            model=spec.name,
            outcome=outcome,
            latency_ms=int((self._clock() - started) * 1000),
            tokens_in=tin,
            tokens_out=tout,
            usd=self._usd(spec, tin, tout),
        )

    async def _admitted(
        self,
        spec: ModelSpec,
        messages: Sequence[Message],
        started: float,
        deadline: float | None = None,
    ) -> tuple[GenerationOutput | None, Attempt]:
        breaker = self._breakers[spec.name]

        def done(outcome: Outcome, tin: int = 0, tout: int = 0) -> Attempt:
            return Attempt(
                model=spec.name,
                outcome=outcome,
                latency_ms=int((self._clock() - started) * 1000),
                tokens_in=tin,
                tokens_out=tout,
                usd=self._usd(spec, tin, tout),
            )

        if not await self.check_health(spec):
            breaker.record_failure()
            return None, done("unreachable")

        tin = tout = 0
        convo = list(messages)
        for repair in (False, True):
            try:
                reply = await self._call_with_retry(spec, convo, deadline)
            except BudgetExhausted:
                # not the model's fault: no breaker failure (the finally frees a probe slot)
                return None, done("budget_exhausted", tin, tout)
            except ProviderTimeout:
                breaker.record_failure()
                return None, done("timeout", tin, tout)
            except ProviderUnreachable:
                breaker.record_failure()
                self._health[spec.name] = (False, self._clock())
                return None, done("unreachable", tin, tout)
            except ProviderTransient:
                breaker.record_failure()
                return None, done("error", tin, tout)
            except ProviderPermanent:
                return None, done("error", tin, tout)
            breaker.record_success()
            tin += reply.tokens_in
            tout += reply.tokens_out
            try:
                return GenerationOutput.model_validate_json(reply.text), done("ok", tin, tout)
            except ValidationError as exc:
                if repair:
                    return None, done("schema_invalid", tin, tout)
                convo = [
                    *messages,
                    {
                        "role": "user",
                        "content": "Your previous reply did not match the required JSON "
                        f"schema ({_error_summary(exc)}). Reply with valid JSON only.",
                    },
                ]
        return None, done("schema_invalid", tin, tout)  # pragma: no cover

    async def _chat(
        self, spec: ModelSpec, messages: Sequence[Message], deadline: float | None
    ) -> ProviderReply:
        """One provider call whose timeout is capped by what is left of the request budget.

        Cancelling the awaiting task closes the HTTP connection, which makes Ollama stop
        generating for it; the hard cap below does exactly that when the budget runs out.
        """
        if deadline is None:
            return await self._provider.chat(spec, messages, self._schema)
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise BudgetExhausted("request budget exhausted")
        capped = spec.model_copy(update={"timeout_s": min(spec.timeout_s, remaining)})
        try:
            return await asyncio.wait_for(
                self._provider.chat(capped, messages, self._schema), timeout=remaining
            )
        except TimeoutError as exc:
            raise BudgetExhausted("request budget exhausted") from exc
        except ProviderTimeout as exc:
            # the provider's own timer fired: it is the budget's cut only if the cap was the
            # smaller limit and the deadline has (nearly) passed
            if remaining < spec.timeout_s and self._clock() >= deadline - 0.5:
                raise BudgetExhausted("request budget exhausted") from exc
            raise

    async def _call_with_retry(
        self, spec: ModelSpec, messages: Sequence[Message], deadline: float | None = None
    ) -> ProviderReply:
        try:
            return await self._chat(spec, messages, deadline)
        except (ProviderUnreachable, ProviderTransient):
            delay = self._config.retry_backoff_s * (0.5 + self._rng.random())
            if deadline is not None:
                delay = max(0.0, min(delay, deadline - self._clock()))
            await self._sleep(delay)
            return await self._chat(spec, messages, deadline)
        except ProviderError:
            raise

    def _record(self, a: Attempt) -> None:
        log.info(
            "llm_call",
            model=a.model,
            outcome=a.outcome,
            latency_ms=a.latency_ms,
            tokens_in=a.tokens_in,
            tokens_out=a.tokens_out,
            usd=a.usd,
        )
