"""Per-request total budget across the model chain (T-070); fake clock, mock provider only."""

import asyncio
import random
from collections.abc import Sequence
from typing import Any

import pytest

from rag_platform.llm import ChainConfig, LLMClient, MockProvider, wrapper
from rag_platform.llm.config import ModelSpec
from rag_platform.llm.provider import (
    Message,
    ProviderReply,
    ProviderTimeout,
    ProviderTransient,
)
from rag_platform.llm.settings import LLMSettings
from tests.unit.test_llm_wrapper import GOOD, MSG, Clock, config


class SlowProvider(MockProvider):
    """Each call burns `cost_s` of fake time; records the timeout it was allowed."""

    def __init__(self, clock: Clock, cost_s: float, *, fail: bool = True) -> None:
        super().__init__()
        self.clock, self.cost_s, self.fail = clock, cost_s, fail
        self.timeouts: list[float] = []

    async def chat(
        self, spec: ModelSpec, messages: Sequence[Message], schema: dict[str, Any] | None
    ) -> ProviderReply:
        self.timeouts.append(spec.timeout_s)
        self.clock.t += self.cost_s
        if self.fail:
            raise ProviderTimeout("slow")
        return ProviderReply(text=GOOD, tokens_in=4, tokens_out=8)


def make(provider: MockProvider, clock: Clock, budget: float, cfg: ChainConfig) -> LLMClient:
    async def sleep(_: float) -> None:
        return None

    return LLMClient(
        cfg,
        provider,
        clock=clock,
        sleep=sleep,
        rng=random.Random(1),  # noqa: S311
        total_budget_s=budget,
    )


def cfg3(timeout_s: float) -> ChainConfig:
    return config(
        models=[
            {"name": n, "model_id": n, "base_url": "http://x.test", "timeout_s": timeout_s}
            for n in ("a", "b", "c")
        ]
    )


async def test_budget_exhaustion_stops_chain_within_budget() -> None:
    clock = Clock()
    p = SlowProvider(clock, cost_s=60)
    r = await make(p, clock, 100, cfg3(240)).generate(MSG)
    assert r.output is None and r.served_model is None
    # a: its own timeout at 60 s; b: cut by the budget; c never called, no extra attempt
    assert [a.outcome for a in r.attempts] == ["timeout", "budget_exhausted"]
    assert clock.t <= 120 and len(p.timeouts) == 2


async def test_single_model_chain_reports_budget_exhausted() -> None:
    clock = Clock()
    p = SlowProvider(clock, cost_s=60)
    one = config(models=[{"name": "a", "model_id": "a", "base_url": "http://x.test"}])
    r = await make(p, clock, 50, one).generate(MSG)
    assert [a.outcome for a in r.attempts] == ["budget_exhausted"]


async def test_budget_cut_is_not_a_breaker_failure_and_frees_probe() -> None:
    clock = Clock()
    p = SlowProvider(clock, cost_s=60)
    cfg = config(breaker_failures=1, breaker_reset_s=30)
    c = make(p, clock, 50, cfg)
    await c.generate(MSG)
    assert c.breaker("a").state == "closed"  # threshold 1 would have opened on a failure
    # half-open probe cut by the budget: slot freed, state unchanged
    c.breaker("a").record_failure()
    clock.t += 31
    assert c.breaker("a").state == "half_open"
    await c.generate(MSG)
    assert c.breaker("a").state == "half_open" and c.breaker("a").allow()


async def test_retry_shares_the_deadline_and_backoff_is_capped() -> None:
    clock = Clock()
    sleeps: list[float] = []

    async def sleep(s: float) -> None:
        sleeps.append(s)

    class Flaky(SlowProvider):
        async def chat(self, spec: ModelSpec, *a: Any) -> ProviderReply:  # type: ignore[override]
            if not self.timeouts:
                self.timeouts.append(spec.timeout_s)
                clock.t += 99.9
                raise ProviderTransient("503")
            return await super().chat(spec, *a)

    p = Flaky(clock, cost_s=0.0, fail=False)
    cfg = config(retry_backoff_s=5.0)
    c = LLMClient(
        cfg,
        p,
        clock=clock,
        sleep=sleep,
        rng=random.Random(1),  # noqa: S311
        total_budget_s=100,
    )
    r = await c.generate(MSG)
    assert sleeps and sleeps[0] <= 0.1001  # capped by the 0.1 s left, not 2.5 to 7.5 s
    assert p.timeouts[1] <= 0.1001 and r.attempts[0].outcome == "ok"  # retry got only the rest


async def test_schema_repair_call_shares_the_deadline() -> None:
    clock = Clock()

    class Bad(SlowProvider):
        async def chat(self, spec: ModelSpec, *a: Any) -> ProviderReply:  # type: ignore[override]
            self.timeouts.append(spec.timeout_s)
            clock.t += 60
            return ProviderReply(text="not json", tokens_in=4, tokens_out=8)

    p = Bad(clock, 0)
    one = config(models=[{"name": "a", "model_id": "a", "base_url": "http://x.test"}])
    r = await make(p, clock, 100, one).generate(MSG)
    assert p.timeouts == [60.0, 40.0] or p.timeouts[1] <= 40.0
    assert [a.outcome for a in r.attempts] == ["schema_invalid"]


async def test_attempt_timeout_capped_by_remaining_budget() -> None:
    clock = Clock()
    p = SlowProvider(clock, cost_s=60)
    await make(p, clock, 100, cfg3(240)).generate(MSG)
    assert p.timeouts == [100, 40]  # not 240


async def test_fast_path_unchanged_and_traces_tokens_usd() -> None:
    clock = Clock()
    c = make(MockProvider([GOOD]), clock, 100, config())
    r = await c.generate(MSG)
    a = r.attempts[0]
    assert r.served_model == "a" and a.outcome == "ok"
    assert a.tokens_in == 4 and a.tokens_out == 8 and a.usd == pytest.approx(0.02)


async def test_zero_budget_means_no_cap() -> None:
    clock = Clock()
    p = SlowProvider(clock, cost_s=500, fail=False)
    r = await make(p, clock, 0, cfg3(240)).generate(MSG)
    assert r.served_model == "a" and p.timeouts == [240]


async def test_hard_cap_cancels_hung_call(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wrapper, "MIN_ATTEMPT_S", 0.0)
    cancelled: list[bool] = []

    class Hang(MockProvider):
        async def chat(self, *a: Any, **k: Any) -> ProviderReply:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
            raise AssertionError("unreachable")

    clock = Clock()
    r = await make(Hang(), clock, 0.05, cfg3(240)).generate(MSG)  # 50 ms real wait
    assert cancelled == [True]
    assert [a.outcome for a in r.attempts] == ["budget_exhausted"]


def test_budget_setting_default_and_validation() -> None:
    assert LLMSettings().request_total_budget_s == 150.0
    with pytest.raises(ValueError):
        LLMSettings(request_total_budget_s=-1)
