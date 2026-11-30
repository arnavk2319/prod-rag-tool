"""Mechanism-proof answer metrics: fake-extractive output run through the real verifier.

Not a model-quality number. Each visible chunk is packed as its own parent with one child id.
The answerer receives only the question and the packed context.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from structlog.testing import capture_logs

from evals.lib import golden_dir
from evals.metrics_retrieval import (
    Corpus,
    GoldCase,
    load_cases,
    load_corpus,
    make_service,
    read_min_score,
    select_split,
)
from rag_platform.generation_settings import GenerationSettings
from rag_platform.llm import ChainConfig, LLMClient, MockProvider
from rag_platform.services.generation import fake_extractive
from rag_platform.services.generation.service import GenerationService
from rag_platform.services.generation.trace import attempt_dict
from rag_platform.services.generation.verifier import (
    PackedUnit,
    VerifyResult,
    citation_validity,
    lexical_groundedness,
    verify,
)


def evaluate(cases: list[Any], visible: Any) -> dict[str, float]:
    results: list[VerifyResult] = []
    for case in cases:
        units = [PackedUnit(c.id, c.text, (f"{c.id}#0",)) for c in visible(case)]
        results.append(verify(fake_extractive.answer(case.question, units).payload, units))
    return {
        "lexical_groundedness": round(lexical_groundedness(results), 6),
        "citation_validity": round(citation_validity(results), 6),
    }


def _fake_only_service(corpus: Corpus, min_score: float) -> GenerationService:
    """The real generation service with the real retrieval service and no LLM in the chain:
    every answer comes from the `fake-extractive` tier, so no model is called."""
    chain = ChainConfig.model_validate(
        {"models": [{"name": "fake-extractive", "kind": "fake-extractive"}]}
    )
    return GenerationService(
        make_service(corpus, min_score),
        LLMClient(chain, MockProvider()),
        settings=GenerationSettings(generation_enabled=True, retrieval_only=False),
    )


def _abstain_rates(cases: list[GoldCase], abstained: dict[str, bool]) -> dict[str, float]:
    oos = [abstained[c.id] for c in cases if c.cls == "out_of_scope"]
    fact = [abstained[c.id] for c in cases if c.cls == "factual"]
    return {
        "abstain_recall": round(sum(oos) / len(oos), 6) if oos else 0.0,
        "false_abstain": round(sum(fact) / len(fact), 6) if fact else 0.0,
    }


def abstention(root: Path) -> dict[str, dict[str, float]]:
    """abstain_recall (out_of_scope answered with an abstention) and false_abstain (factual
    answered with an abstention), per split, through retrieval and the generation service with
    the fake provider. Mechanism proof, not model quality."""
    gold = golden_dir(root)
    corpus = load_corpus(gold / "corpus.yaml")
    cases = [
        c for c in load_cases(gold / "smoke.yaml", corpus) if c.cls in ("out_of_scope", "factual")
    ]
    svc = _fake_only_service(corpus, read_min_score(root)[0])

    async def go() -> dict[str, bool]:
        return {
            c.id: (
                await svc.answer(
                    c.question,
                    tenant_id=c.tenant,
                    user_labels=corpus.roles[c.role],
                    as_of=corpus.as_of,
                )
            ).outcome
            == "abstained"
            for c in cases
        }

    with capture_logs():
        abstained = asyncio.run(go())
    return {
        "gate": _abstain_rates(select_split(cases, "gate"), abstained),
        "tune": _abstain_rates(select_split(cases, "tune"), abstained),
    }


def answer_cases(root: Path) -> dict[str, dict[str, Any]]:
    """Per smoke case: outcome, served_model ("none" when no model answered) and attempts, from
    the real generation service with the fake-only chain. Deterministic: no model, no clock
    values (the fake tier reports latency 0)."""
    gold = golden_dir(root)
    corpus = load_corpus(gold / "corpus.yaml")
    cases = load_cases(gold / "smoke.yaml", corpus)
    svc = _fake_only_service(corpus, read_min_score(root)[0])

    async def go() -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for c in cases:
            r = await svc.answer(
                c.question,
                tenant_id=c.tenant,
                user_labels=corpus.roles[c.role],
                as_of=corpus.as_of,
            )
            out[c.id] = {
                "outcome": r.outcome,
                "served_model": r.versions.served_model or "none",
                "attempts": [attempt_dict(a) for a in r.attempts],
            }
        return out

    with capture_logs():
        return asyncio.run(go())
