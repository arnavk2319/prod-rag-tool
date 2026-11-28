import inspect

import pytest
from evals.lib import REPO_ROOT
from evals.metrics_answer import evaluate
from evals.run import load_suite, visible_context

from rag_platform.services.generation import fake_extractive as fx
from rag_platform.services.generation import verifier as vmod
from rag_platform.services.generation.verifier import PackedUnit, verify

MIN_GROUNDED = 0.95
MIN_VALID = 0.98


@pytest.fixture(scope="module")
def cases():
    return load_suite(REPO_ROOT / "evals" / "suites" / "smoke.jsonl")


def test_smoke_metrics_meet_acceptance(cases):
    m = evaluate(cases, visible_context)
    assert m["lexical_groundedness"] >= MIN_GROUNDED
    assert m["citation_validity"] >= MIN_VALID


def test_metrics_deterministic(cases):
    assert evaluate(cases, visible_context) == evaluate(cases, visible_context)


def test_mutation_strict_ratio_breaks_metrics(cases, monkeypatch):
    monkeypatch.setattr(vmod, "QUOTE_MIN_RATIO", 101.0)
    m = evaluate(cases, visible_context)
    assert m["lexical_groundedness"] < MIN_GROUNDED
    assert m["citation_validity"] < MIN_VALID


def test_mutation_rejecting_verifier_breaks_metrics(cases, monkeypatch):
    monkeypatch.setattr(vmod, "_check_claim", lambda c, u: "no_citation")
    m = evaluate(cases, visible_context)
    assert m["lexical_groundedness"] < MIN_GROUNDED
    assert m["citation_validity"] < MIN_VALID


def test_mutation_answerer_citing_wrong_parent_breaks_metrics(cases, monkeypatch):
    real = fx.answer

    def wrong(question, context):
        a = real(question, context)
        return fx.FakeAnswer(
            a.payload.replace('"chunk_ids": ["', '"chunk_ids": ["ghost-'), a.served_model
        )

    monkeypatch.setattr(fx, "answer", wrong)
    m = evaluate(cases, visible_context)
    assert m["citation_validity"] < MIN_VALID


def test_every_answer_passes_verifier_by_construction(cases):
    for case in cases:
        units = [PackedUnit(c.id, c.text, (f"{c.id}#0",)) for c in visible_context(case)]
        r = verify(fx.answer(case.question, units).payload, units)
        assert r.status in ("verified", "abstained"), case.id


def test_answerer_never_sees_expectations_and_is_pure(cases):
    assert list(inspect.signature(fx.answer).parameters) == ["question", "context"]
    case = cases[0]
    units = [PackedUnit(c.id, c.text, ()) for c in visible_context(case)]
    assert fx.answer(case.question, units) == fx.answer(case.question, units)
    assert "must_contain" not in inspect.getsource(fx)
    assert "gold_chunk_ids" not in inspect.getsource(fx)


def test_served_model_label_always_present():
    assert fx.answer("", []).served_model["label"] == "fallback answer, no LLM"
    ctx = [PackedUnit("a", "Some text here ok.", ())]
    assert fx.answer("text", ctx).served_model["id"] == "fake-extractive"
