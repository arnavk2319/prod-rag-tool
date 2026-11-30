"""T-014 extras: metric math, mutation tests, hash, check --proposed, determinism."""

import copy
import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from evals import check, run, tune_rerank
from evals import metrics_retrieval as mr
from evals.lib import REPO_ROOT, inputs_hash, is_approved, section_key, wilson_interval
from evals.metrics_leak import InMemorySource

from tests.evals_paths import ACTIVE_GOLD, ACTIVE_THRESHOLDS

GOLD = ACTIVE_GOLD
TMP_GOLD = "evals/golden_proposed"  # a throwaway root has no APPROVED marker
REQUIRED = {
    "id", "class", "tenant", "role", "question", "gold_chunks",
    "must_contain", "must_not_contain", "split",
}  # fmt: skip


def _raw() -> dict[str, Any]:
    return json.loads((GOLD / "smoke.yaml").read_text())


@pytest.fixture(scope="module")
def corpus() -> mr.Corpus:
    return mr.load_corpus(GOLD / "corpus.yaml")


def test_raw_case_fields_and_gold_chunks_exist() -> None:
    chunk_ids = {c["chunk_id"] for c in json.loads((GOLD / "corpus.yaml").read_text())["chunks"]}
    for c in _raw()["cases"]:
        assert set(c) >= REQUIRED, c["id"]
        assert c["split"] in {"tune", "gate"}
        assert set(c["gold_chunks"]) <= chunk_ids, c["id"]


def _case(gold: tuple[str, ...]) -> mr.GoldCase:
    return mr.GoldCase("x", "factual", "t", "r", "q", gold, (), (), "gate")


def test_metric_math_hand_computed() -> None:
    # gold {a,b}; ranking x,a,y,b: recall@5 = 1, hit = 1, rr = 1/2
    gold = {"a", "b"}
    ranked = ["x", "a", "y", "b"]
    dcg = 1 / 1.5849625007211562 + 1 / 2.321928094887362  # ranks 2 and 4
    ideal = 1 + 1 / 1.5849625007211562  # log2(2)=1, log2(3)
    assert mr._ndcg(ranked, gold) == pytest.approx(dcg / ideal)
    assert mr._ndcg(["a", "b"], gold) == pytest.approx(1.0)
    # beyond cutoff k is ignored
    assert mr._ndcg(["x"] * 10 + ["a"], {"a"}) == 0.0
    # aggregate: two cases, hand-averaged
    c1, c2 = _case(("a",)), _case(("b", "c"))
    c2 = mr.GoldCase("y", "factual", "t", "r", "q", ("b", "c"), (), (), "gate")
    res = {
        "x": {"recall5": 1.0, "hit5": 1.0, "rr": 0.5, "ndcg10": 0.6, "ctx_recall": 1.0,
              "contains": 1.0, "weak": False},
        "y": {"recall5": 0.5, "hit5": 1.0, "rr": 1.0, "ndcg10": 0.8, "ctx_recall": 0.5,
              "contains": 0.0, "weak": False},
    }  # fmt: skip
    m = mr.aggregate([c1, c2], res)
    assert m["recall_at_5"] == 0.75 and m["hit_at_5"] == 1.0 and m["mrr"] == 0.75
    assert m["ndcg_at_10"] == pytest.approx(0.7) and m["context_recall"] == 0.75
    assert mr.aggregate([], {})["recall_at_5"] == 0.0


def test_wilson_interval_known_values() -> None:
    assert wilson_interval(0, 0) == (0.0, 0.0)
    lo, hi = wilson_interval(8, 10)
    assert (lo, hi) == pytest.approx((0.490162, 0.943317), abs=1e-5)
    lo, hi = wilson_interval(10, 10)
    assert hi == 1.0 and lo == pytest.approx(0.722467, abs=1e-5)
    assert wilson_interval(0, 10)[0] == 0.0


def test_mutated_source_fires_hard_zeros(
    monkeypatch: pytest.MonkeyPatch, corpus: mr.Corpus
) -> None:
    cases = mr.load_cases(GOLD / "smoke.yaml", corpus)
    assert mr.hard_zero_counts(corpus, cases) == {
        "tenant_leak": 0, "acl_leak": 0, "stale_retrieval": 0,
    }  # fmt: skip
    real = mr.InMemorySource

    def broken(drop: list[str]):  # type: ignore[no-untyped-def]
        def make(recs, tokenize=None):  # type: ignore[no-untyped-def]
            return real(recs, tokenize=tokenize, drop=drop)

        return make

    monkeypatch.setattr(mr, "InMemorySource", broken(["tenant"]))
    assert mr.hard_zero_counts(corpus, cases)["tenant_leak"] > 0
    monkeypatch.setattr(mr, "InMemorySource", broken(["child_acl", "parent_acl"]))
    assert mr.hard_zero_counts(corpus, cases)["acl_leak"] > 0
    stale = ["child_eff", "parent_eff", "child_exp", "parent_exp"]
    monkeypatch.setattr(mr, "InMemorySource", broken(stale))
    assert mr.hard_zero_counts(corpus, cases)["stale_retrieval"] > 0


def test_inmemory_source_rejects_unknown_predicate(corpus: mr.Corpus) -> None:
    with pytest.raises(ValueError):
        InMemorySource(corpus.recs, drop=["nope"])


def test_empty_tune_split_fails_loudly(tmp_path: Path) -> None:
    root = tmp_path / "r"
    shutil.copytree(GOLD, root / TMP_GOLD)
    p = root / TMP_GOLD / "smoke.yaml"
    data = json.loads(p.read_text())
    data["cases"] = [c for c in data["cases"] if c["split"] != "tune"]
    p.write_text(json.dumps(data))
    with pytest.raises((ValueError, ZeroDivisionError, IndexError)):
        tune_rerank.run(root)


def _report_and_thr() -> tuple[dict[str, Any], dict[str, Any]]:
    report = json.loads((REPO_ROOT / "evals/results/latest.json").read_text())
    thr = json.loads(ACTIVE_THRESHOLDS.read_text())
    return report, thr


def test_check_proposed_hard_zero_nonzero_fails() -> None:
    report, thr = _report_and_thr()
    bad = copy.deepcopy(report)
    bad[section_key()]["metrics"]["acl_leak"] = 1
    assert any("acl_leak" in e for e in check.check_proposed(bad, thr, section_key()))


def test_check_proposed_each_retrieval_gate_below_threshold_fails() -> None:
    report, thr = _report_and_thr()
    for name, limit in thr["retrieval"].items():
        bad = copy.deepcopy(report)
        bad[section_key()]["metrics"][name] = limit - 0.01
        assert any(name in e for e in check.check_proposed(bad, thr, section_key())), name


def test_check_proposed_skips_only_pending() -> None:
    report, thr = _report_and_thr()
    pending = set(thr["_pending_metrics"])
    metrics = report[section_key()]["metrics"]
    # T-021 now computes several pending metrics; those present are gated (below), the rest are
    # still skipped while absent (abstain_recall etc. are reported, not gated).
    absent = pending - set(metrics)
    assert absent and "abstain_recall" in absent
    assert check.check_proposed(report, thr, section_key()) == []
    lowered = copy.deepcopy(report)
    lowered[section_key()]["metrics"]["citation_support"] = 0.0
    assert any("citation_support" in e for e in check.check_proposed(lowered, thr, section_key()))
    # a non-pending thresholded metric that is missing is an error
    bad = copy.deepcopy(report)
    del bad[section_key()]["metrics"]["mrr"]
    assert any("mrr" in e for e in check.check_proposed(bad, thr, section_key()))
    # un-listing a pending metric makes its absence an error
    thr2 = copy.deepcopy(thr)
    thr2["_pending_metrics"] = [m for m in thr["_pending_metrics"] if m != "avg_steps"]
    assert any("avg_steps" in e for e in check.check_proposed(report, thr2, section_key()))


def test_proposed_never_replaces_approved_thresholds(tmp_path: Path) -> None:
    thr_file = REPO_ROOT / "evals/thresholds.json"
    before = thr_file.read_bytes()
    assert check.main(["--proposed", "--thresholds", str(ACTIVE_THRESHOLDS)]) == 0
    assert check.main([]) == 0
    assert thr_file.read_bytes() == before
    approved = json.loads(before)
    if not is_approved():
        assert "_pending_metrics" not in approved
        # the legacy table ignores the proposed section: removing it changes nothing
        report = json.loads((REPO_ROOT / "evals/results/latest.json").read_text())
        stripped = {k: v for k, v in report.items() if k != section_key()}
        assert check.check_thresholds(stripped["metrics"], approved, stripped["suite"]) == (
            check.check_thresholds(report["metrics"], approved, report["suite"])
        )


def test_golden_hash_changes_when_a_case_changes(tmp_path: Path) -> None:
    root = tmp_path / "r"
    shutil.copytree(GOLD, root / TMP_GOLD)
    shutil.copy(ACTIVE_THRESHOLDS, root / "evals/thresholds.proposed.json")
    h0, inputs0 = mr._sha([root / TMP_GOLD / "smoke.yaml"]), inputs_hash(root)
    p = root / TMP_GOLD / "smoke.yaml"
    data = json.loads(p.read_text())
    data["cases"][0]["question"] += " changed"
    p.write_text(json.dumps(data, sort_keys=True, indent=1))
    assert mr._sha([p]) != h0
    assert inputs_hash(root) != inputs0


def test_two_runs_are_byte_identical(tmp_path: Path) -> None:
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    assert run.main(["--suite", "smoke", "--out", str(a)]) == 0
    assert run.main(["--suite", "smoke", "--out", str(b)]) == 0
    assert a.read_bytes() == b.read_bytes()
    assert section_key() in json.loads(a.read_text())
