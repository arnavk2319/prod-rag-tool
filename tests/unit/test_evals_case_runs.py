"""T-020: per-case eval entries say which model answered and list the chain attempts."""

from pathlib import Path

from evals.metrics_answer import answer_cases

ROOT = Path(__file__).resolve().parents[2]


def test_case_runs_have_served_model_and_attempts() -> None:
    runs = answer_cases(ROOT)
    assert runs and runs == answer_cases(ROOT)
    for r in runs.values():
        assert isinstance(r["served_model"], str) and r["served_model"]
        assert isinstance(r["attempts"], list)
    answered = [r for r in runs.values() if r["outcome"] == "answered"]
    assert answered and all(r["served_model"] == "fake-extractive" for r in answered)
    assert all(a["model"] == "fake-extractive" for r in answered for a in r["attempts"])
