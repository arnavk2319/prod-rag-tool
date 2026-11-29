"""Provider faults through the real LLMClient and GenerationService (scripted provider, no network).

Each test id is a row in docs/failure-matrix.md. A degraded state must show in the response
(`outcome`, `mode`, `served_model`, `banner`) and in metrics (`rag_generation_total`,
`rag_llm_requests_total`, `rag_llm_fallback_total`).
"""

import asyncio
from collections.abc import Callable

import httpx
import pytest
from structlog.testing import capture_logs
from test_generation_chain import (  # type: ignore[import-not-found]
    BAD,
    GOOD,
    PARENT,
    FixedRetriever,
    Policies,
    Q,
    ask,
    called,
    chain,
    make,
    passage,
)

from rag_platform.generation_settings import GenerationSettings
from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.llm import LLMClient, MockProvider
from rag_platform.llm.provider import (
    OpenAICompatProvider,
    ProviderPermanent,
    ProviderTimeout,
    ProviderTransient,
    ProviderUnreachable,
)
from rag_platform.services.generation.service import GenerationService
from rag_platform.trace_settings import TraceSettings
from tests.chaos.conftest import Delta


async def _nosleep(_: float) -> None:
    return None


def _outcomes(r) -> list[tuple[str, str]]:  # type: ignore[no-untyped-def]
    return [(a.model, a.outcome) for a in r.attempts]


async def test_provider_timeout_falls_through_to_next_model() -> None:
    d = Delta("rag_llm_requests_total", model="a", outcome="timeout")
    fb = Delta("rag_llm_fallback_total", **{"from": "a", "to": "b", "reason": "timeout"})
    svc, provider, _, _ = make({"a": [ProviderTimeout()], "b": [GOOD]})
    r = await ask(svc)
    assert called(provider) == ["a", "b"]  # a timeout is not retried
    assert _outcomes(r) == [("a", "timeout"), ("b", "ok")]
    assert r.outcome == "answered" and r.mode == "generated" and r.versions.served_model == "b"
    assert d.value == 1 and fb.value == 1


async def test_provider_unreachable_retries_once_then_falls_through() -> None:
    svc, provider, _, _ = make({"a": [ProviderUnreachable(), ProviderUnreachable()], "b": [GOOD]})
    r = await ask(svc)
    assert called(provider) == ["a", "a", "b"]
    assert _outcomes(r) == [("a", "unreachable"), ("b", "ok")]


async def test_provider_health_down_skips_model_without_calling_it() -> None:
    provider = MockProvider({"b": [GOOD]})
    real_health = provider.health

    async def health(spec):  # type: ignore[no-untyped-def]
        return False if spec.name == "a" else await real_health(spec)

    provider.health = health  # type: ignore[method-assign]
    client = LLMClient(chain(), provider, sleep=_nosleep)
    svc = _service(client)
    r = await ask(svc)
    assert called(provider) == ["b"]
    assert _outcomes(r) == [("a", "unreachable"), ("b", "ok")]


async def test_provider_5xx_retries_once_then_falls_through() -> None:
    svc, provider, _, _ = make({"a": [ProviderTransient("http 503")] * 2, "b": [GOOD]})
    r = await ask(svc)
    assert called(provider) == ["a", "a", "b"]
    assert _outcomes(r) == [("a", "error"), ("b", "ok")]


async def test_provider_429_retries_once_then_falls_through() -> None:
    svc, provider, _, _ = make({"a": [ProviderTransient("http 429"), GOOD]})
    r = await ask(svc)  # the single retry succeeds: still served by a
    assert called(provider) == ["a", "a"] and r.versions.served_model == "a"
    svc2, provider2, _, _ = make({"a": [ProviderTransient("http 429")] * 2, "b": [GOOD]})
    r2 = await ask(svc2)
    assert _outcomes(r2) == [("a", "error"), ("b", "ok")]


async def test_provider_4xx_is_permanent_and_not_retried() -> None:
    svc, provider, _, _ = make({"a": [ProviderPermanent("http 400")], "b": [GOOD]})
    r = await ask(svc)
    assert called(provider) == ["a", "b"] and _outcomes(r)[0] == ("a", "error")


async def test_malformed_provider_json_gets_one_repair_then_next_model() -> None:
    svc, provider, _, _ = make({"a": ["{not json", '{"answer": 3}'], "b": [GOOD]})
    r = await ask(svc)
    assert called(provider) == ["a", "a", "b"]
    assert _outcomes(r) == [("a", "schema_invalid"), ("b", "ok")]


async def test_unsupported_claim_from_provider_is_rejected_not_served() -> None:
    svc, _, _, _ = make({"a": [BAD], "b": [BAD]})
    r = await ask(svc)
    assert r.mode == "fallback" and r.versions.served_model == "fake-extractive"
    assert [a.outcome for a in r.attempts][:2] == ["verify_failed", "verify_failed"]


async def test_all_providers_down_serves_fake_extractive_and_reports_it() -> None:
    gen = Delta("rag_generation_total", outcome="answered", mode="fallback")
    fb = Delta(
        "rag_llm_fallback_total", **{"from": "b", "to": "fake-extractive", "reason": "error"}
    )
    boom = [ProviderTransient("http 500")] * 2
    svc, _, _, _ = make({"a": list(boom), "b": list(boom)})
    r = await ask(svc)
    assert r.outcome == "answered" and r.mode == "fallback" and not r.cacheable
    assert r.versions.served_model == "fake-extractive" and r.citations
    assert _outcomes(r)[-1] == ("fake-extractive", "ok")
    assert gen.value == 1 and fb.value == 1


async def test_all_providers_unhealthy_serves_fake_extractive_without_any_call() -> None:
    provider = MockProvider(healthy=False)
    svc = _service(LLMClient(chain(), provider, sleep=_nosleep))
    r = await ask(svc)
    assert provider.calls == [] and r.mode == "fallback" and r.outcome == "answered"


async def test_chain_exhausted_without_fake_tier_abstains_never_guesses() -> None:
    svc, _, _, _ = make({"a": [ProviderTimeout()], "b": [ProviderTimeout()]}, fake=False)
    r = await ask(svc)
    assert r.outcome == "abstained" and r.reason == "chain_exhausted" and not r.cacheable
    assert r.versions.served_model is None and not r.citations


async def test_client_internal_error_degrades_to_fallback_tier() -> None:
    svc, _, _, client = make({})

    async def boom(*a, **k):  # type: ignore[no-untyped-def]
        raise RuntimeError("client bug with secret prompt text")

    client.generate = boom  # type: ignore[method-assign]
    with capture_logs() as logs:
        r = await ask(svc)
    assert r.mode == "fallback" and r.outcome == "answered"
    assert "secret prompt text" not in repr(logs)  # error class only, never the message


async def test_kill_switch_runs_evidence_only_with_no_model_call() -> None:
    gen = Delta("rag_generation_total", outcome="evidence_only", mode="evidence_only")
    svc, provider, _, _ = make({"a": [GOOD]})
    r = await ask(svc, retrieval_only=True)
    assert provider.calls == []
    assert r.outcome == "evidence_only" and r.banner and r.evidence and not r.cacheable
    assert gen.value == 1


# --- circuit breaker --------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _service(client: LLMClient, **kw) -> GenerationService:  # type: ignore[no-untyped-def]
    return GenerationService(
        FixedRetriever([passage()]),
        client,
        policies=Policies(),  # type: ignore[arg-type]
        settings=GenerationSettings(),
        guard_settings=GuardrailSettings(),
        **kw,
    )


async def test_breaker_opens_after_threshold_and_skips_the_model() -> None:
    provider = MockProvider({"a": [ProviderTimeout()] * 2, "b": [GOOD] * 3})
    clock = Clock()
    client = LLMClient(chain(), provider, clock=clock, sleep=_nosleep)
    svc = _service(client)
    for _ in range(2):  # breaker_failures=2
        await ask(svc)
    assert client.breaker("a").state == "open"
    provider.calls.clear()
    r = await ask(svc)
    assert called(provider) == ["b"]  # a is not called while open
    assert _outcomes(r) == [("a", "breaker_open"), ("b", "ok")]


async def test_breaker_half_open_probe_recovers_and_closes() -> None:
    provider = MockProvider({"a": [ProviderTimeout()] * 2 + [GOOD], "b": [GOOD] * 2})
    clock = Clock()
    client = LLMClient(chain(), provider, clock=clock, sleep=_nosleep)
    svc = _service(client)
    for _ in range(2):
        await ask(svc)
    assert client.breaker("a").state == "open"
    clock.t += client.chain.breaker_reset_s + 1
    assert client.breaker("a").state == "half_open"
    r = await ask(svc)  # one probe goes to a and succeeds
    assert r.versions.served_model == "a" and client.breaker("a").state == "closed"


async def test_breaker_half_open_failed_probe_reopens() -> None:
    provider = MockProvider({"a": [ProviderTimeout()] * 3, "b": [GOOD] * 3})
    clock = Clock()
    client = LLMClient(chain(), provider, clock=clock, sleep=_nosleep)
    svc = _service(client)
    for _ in range(2):
        await ask(svc)
    clock.t += client.chain.breaker_reset_s + 1
    r = await ask(svc)  # the probe times out
    assert _outcomes(r)[0] == ("a", "timeout") and client.breaker("a").state == "open"
    r = await ask(svc)  # no second probe until the next cool-down
    assert _outcomes(r)[0] == ("a", "breaker_open")


async def test_breaker_half_open_admits_exactly_one_concurrent_probe() -> None:
    provider = MockProvider({"a": [ProviderTimeout()] * 2, "b": [GOOD] * 4})
    clock = Clock()
    client = LLMClient(chain(), provider, clock=clock, sleep=_nosleep)
    svc = _service(client)
    for _ in range(2):
        await ask(svc)
    clock.t += client.chain.breaker_reset_s + 1
    assert client.breaker("a").allow() is True  # the probe slot is taken
    assert client.breaker("a").allow() is False  # a second caller is refused


# --- HTTP-level mapping (real OpenAICompatProvider over httpx.MockTransport) --------------------


def _http_client(handler: Callable[[httpx.Request], httpx.Response]) -> tuple[LLMClient, list[str]]:
    seen: list[str] = []

    def wrapped(req: httpx.Request) -> httpx.Response:
        seen.append(f"{req.method} {req.url.path}")
        return handler(req)

    provider = OpenAICompatProvider(httpx.MockTransport(wrapped))
    return LLMClient(chain(), provider, sleep=_nosleep), seen


def _ok_tags(req: httpx.Request, then: httpx.Response | Exception) -> httpx.Response:
    if req.url.path == "/api/tags":
        return httpx.Response(200, json={})
    if isinstance(then, Exception):
        raise then
    return then


@pytest.mark.parametrize(
    ("then", "outcome"),
    [
        (httpx.Response(503, text="upstream boom with prompt text"), "error"),
        (httpx.Response(429, headers={"retry-after": "1"}), "error"),
        (httpx.Response(200, text="<html>gateway</html>"), "error"),  # malformed body
        (httpx.Response(200, json={"choices": []}), "error"),
        (httpx.ReadTimeout("slow"), "timeout"),
        (httpx.ConnectError("refused"), "unreachable"),
        (httpx.ConnectTimeout("no route"), "unreachable"),
    ],
    ids=["5xx", "429", "bad-body", "no-choices", "read-timeout", "refused", "connect-timeout"],
)
async def test_http_fault_maps_to_outcome_and_chain_ends_in_fake_extractive(
    then: httpx.Response | Exception, outcome: str
) -> None:
    client, seen = _http_client(lambda req: _ok_tags(req, then))
    svc = _service(client)
    r = await ask(svc)
    assert r.mode == "fallback" and r.versions.served_model == "fake-extractive"
    assert _outcomes(r)[0] == ("a", outcome) and _outcomes(r)[1] == ("b", outcome)
    assert seen.count("POST /v1/chat/completions") >= 2


async def test_http_malformed_choice_content_is_schema_invalid() -> None:
    body = {"choices": [{"message": {"content": "plain prose, not JSON"}}], "usage": {}}
    client, _ = _http_client(lambda req: _ok_tags(req, httpx.Response(200, json=body)))
    r = await ask(_service(client))
    assert _outcomes(r)[0] == ("a", "schema_invalid") and r.mode == "fallback"


# --- trace write failure and slow trace write ---------------------------------------------------


class FailingTraces:
    def __init__(self, exc: Exception | None = None, hang: bool = False) -> None:
        self.exc, self.hang, self.calls = exc, hang, 0

    async def write(self, rec: object) -> None:
        self.calls += 1
        if self.hang:
            await asyncio.Event().wait()  # never set: only wait_for ends it
        if self.exc:
            raise self.exc


async def test_trace_write_failure_does_not_fail_the_request_and_is_counted() -> None:
    d = Delta("rag_trace_write_failed_total", reason="OperationalError")
    traces = FailingTraces(RuntimeError("x"))
    traces.exc = type("OperationalError", (Exception,), {})("db down: host=secret")
    svc, *_ = make({"a": [GOOD]})
    svc._traces = traces  # noqa: SLF001
    with capture_logs() as logs:
        r = await ask(svc)
    assert r.outcome == "answered" and traces.calls == 1 and d.value == 1
    assert any(e["event"] == "trace_write_failed" for e in logs)
    assert "host=secret" not in repr(logs)


async def test_trace_write_hang_is_abandoned_after_the_timeout() -> None:
    d = Delta("rag_trace_write_failed_total", reason="timeout")
    svc, *_ = make({"a": [GOOD]})
    svc._traces = FailingTraces(hang=True)  # noqa: SLF001
    svc._trace_settings = TraceSettings(trace_write_timeout_s=0.1)  # noqa: SLF001
    r = await asyncio.wait_for(ask(svc), timeout=5)  # bounded: a hang would trip this
    assert r.outcome == "answered" and d.value == 1


# --- no raw prompt or document text in logs during failures -----------------------------------


@pytest.mark.parametrize(
    "script", [{"a": [ProviderTimeout("p " + Q)] * 2}, {"a": ["{bad", "{bad"]}]
)
async def test_failure_logs_carry_no_question_or_document_text(script: dict) -> None:  # type: ignore[type-arg]
    svc, *_ = make(script)
    svc._traces = FailingTraces(RuntimeError(PARENT))  # noqa: SLF001
    with capture_logs() as logs:
        await ask(svc)
    text = repr(logs)
    assert "reimbursed" not in text and Q not in text and PARENT not in text
    assert any(e["event"] == "llm_call" for e in logs)
