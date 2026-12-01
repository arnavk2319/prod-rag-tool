"""Budget stop at the service level: degraded fallback, abstain, trace reason (no network)."""

import random

from rag_platform.generation_settings import GenerationSettings
from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.llm import LLMClient
from rag_platform.services.generation.service import ABSTAIN_TEXT, GenerationService
from tests.integration.test_generation_chain import (
    LABELS,
    FixedRetriever,
    Policies,
    Q,
    chain,
    passage,
)
from tests.unit.test_llm_budget import SlowProvider
from tests.unit.test_llm_wrapper import Clock


def svc(fake: bool) -> tuple[GenerationService, Clock]:
    clock = Clock()

    async def nosleep(_: float) -> None:
        return None

    client = LLMClient(
        chain(fake),
        SlowProvider(clock, cost_s=60),
        clock=clock,
        sleep=nosleep,
        rng=random.Random(1),  # noqa: S311
        total_budget_s=100,
    )
    s = GenerationService(
        FixedRetriever([passage()]),
        client,
        policies=Policies(),
        settings=GenerationSettings(),
        guard_settings=GuardrailSettings(),
    )
    return s, clock


async def test_budget_stop_falls_back_to_fake_extractive() -> None:
    s, clock = svc(True)
    r = await s.answer(Q, tenant_id="t1", user_labels=LABELS)
    assert r.outcome == "answered" and r.mode == "fallback" and not r.cacheable
    assert r.reason == "budget_exhausted" and r.versions.served_model == "fake-extractive"
    assert r.attempts[-2].outcome == "budget_exhausted" and clock.t <= 120


async def test_budget_stop_abstains_when_fallback_disabled() -> None:
    s, _ = svc(False)
    r = await s.answer(Q, tenant_id="t1", user_labels=LABELS)
    assert r.outcome == "abstained" and r.answer == ABSTAIN_TEXT and not r.cacheable
    assert r.reason == "budget_exhausted"
