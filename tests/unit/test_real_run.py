"""Pure helpers of the real-model run (no network, no model)."""

import json
from pathlib import Path

import pytest
from evals.real_run import abstain_rates, compare, pctl, pick_model, summarise_attempts

from rag_platform.llm.config import load_chain_config

ROOT = Path(__file__).resolve().parents[2]


def att(model: str, outcome: str, ms: int = 100, tin: int = 10, tout: int = 5) -> dict:
    return {
        "model": model,
        "outcome": outcome,
        "latency_ms": ms,
        "tokens_in": tin,
        "tokens_out": tout,
    }


def test_pctl_nearest_rank() -> None:
    assert pctl([], 0.5) is None
    assert pctl([10, 20, 30, 40], 0.5) == 20
    assert pctl([10, 20, 30, 40], 0.95) == 40


def test_summarise_attempts_rates() -> None:
    runs = [
        {"mode": "generated", "attempts": [att("m", "ok", 100)]},
        {"mode": "fallback", "attempts": [att("m", "verify_failed", 300)]},
        {"mode": "fallback", "attempts": [att("m", "schema_invalid", 200)]},
        {"mode": "none", "attempts": []},  # weak evidence: never reached the model
    ]
    s = summarise_attempts(runs, "m")
    assert s["calls"] == 3
    assert s["schema_valid_rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert s["verify_fail_rate"] == 0.5
    assert s["fallback_rate"] == pytest.approx(2 / 3, abs=1e-3)
    assert s["cases_reaching_model"] == 3
    assert s["latency_ms"]["p50"] == 200
    assert s["tokens_out"] == 15


def test_summarise_attempts_empty() -> None:
    s = summarise_attempts([], "m")
    assert s["schema_valid_rate"] is None and s["fallback_rate"] is None


def test_compare_reports_failures_and_never_edits_table() -> None:
    table = {
        "answer": {"must_contain": 0.9},
        "safety": {"max_pii_in_output": 0},
        "abstention": {"abstain_recall": 0.95, "max_false_abstain": 0.1},
        "performance": {"p95_latency_s": 8},
    }
    before = json.dumps(table)
    checks = compare(
        {"must_contain": 0.5, "pii_in_output": 0.0},
        {"abstain_recall": 1.0, "false_abstain": 0.3},
        12.0,
        table,
    )
    assert checks["must_contain"]["pass"] is False
    assert checks["max_pii_in_output"]["pass"] is True
    assert checks["abstain_recall"]["pass"] is True
    assert checks["max_false_abstain"]["pass"] is False
    assert checks["p95_latency_s"]["pass"] is False
    assert json.dumps(table) == before


def test_compare_missing_value_fails() -> None:
    checks = compare(
        {}, {"abstain_recall": None, "false_abstain": None}, None, {"answer": {"mrr": 1}}
    )
    assert checks["mrr"]["pass"] is False


def test_abstain_rates() -> None:
    class C:
        def __init__(self, id: str, cls: str) -> None:
            self.id, self.cls = id, cls

    cases = [C("a", "out_of_scope"), C("b", "out_of_scope"), C("c", "factual"), C("d", "factual")]
    runs = {
        k: {"outcome": o}
        for k, o in {"a": "abstained", "b": "answered", "c": "answered", "d": "abstained"}.items()
    }
    r = abstain_rates(cases, runs)
    assert r["abstain_recall"] == 0.5 and r["false_abstain"] == 0.5


def test_pick_model_by_name_and_tag() -> None:
    chain = load_chain_config(ROOT / "config" / "models.yaml")
    assert pick_model(chain, "qwen").name == "qwen"
    tag = pick_model(chain, "qwen").model_id
    assert pick_model(chain, tag).name == "qwen"
    with pytest.raises(ValueError):
        pick_model(chain, "fake-extractive")


def test_models_pinned_to_explicit_quantised_tags() -> None:
    chain = load_chain_config(ROOT / "config" / "models.yaml")
    tags = [m.model_id for m in chain.models if m.kind == "ollama"]
    assert len(tags) == 3
    assert all(t.count(":") == 1 and t.split(":")[1] not in ("latest", "") for t in tags)
    assert all("q4_K_M" in t for t in tags)


def test_pull_script_reads_model_id() -> None:
    sh = (ROOT / "scripts" / "ollama-pull.sh").read_text(encoding="utf-8")
    assert "model_id" in sh and "ollama_tag" not in sh


def test_compose_image_matches_pin() -> None:
    from evals.real_run import compose_ollama_image

    img = compose_ollama_image(ROOT)
    assert img.startswith("ollama/ollama:") and img != "ollama/ollama:0.12.6"
