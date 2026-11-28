"""Retrieval evals over the proposed golden set: shape, determinism, tuning on `tune` only."""

import json
import re
import shutil
from collections import Counter
from datetime import date
from pathlib import Path

import pytest
from evals import check, metrics_data, tune_rerank
from evals import metrics_retrieval as mr
from evals.lib import REPO_ROOT, section_key
from evals.metrics_leak import InMemorySource, violations

from tests.evals_paths import ACTIVE_GOLD, ACTIVE_THRESHOLDS

GOLD = ACTIVE_GOLD
TMP_GOLD = "evals/golden_proposed"  # a throwaway root has no APPROVED marker


@pytest.fixture(scope="module")
def corpus() -> mr.Corpus:
    return mr.load_corpus(GOLD / "corpus.yaml")


@pytest.fixture(scope="module")
def cases(corpus: mr.Corpus) -> list[mr.GoldCase]:
    return mr.load_cases(GOLD / "smoke.yaml", corpus)


def test_golden_shape(cases: list[mr.GoldCase]) -> None:
    assert 50 <= len(cases) <= 80
    per = Counter(c.cls for c in cases)
    assert set(per) == set(mr.CLASSES) and min(per.values()) >= 8
    for cls in mr.CLASSES:
        splits = {c.split for c in cases if c.cls == cls}
        assert splits == {"tune", "gate"}, cls
    tune_share = sum(c.split == "tune" for c in cases) / len(cases)
    assert 0.35 <= tune_share <= 0.45


def test_golden_has_no_pii_and_is_synthetic(corpus: mr.Corpus) -> None:
    blob = (GOLD / "corpus.yaml").read_text() + (GOLD / "smoke.yaml").read_text()
    assert not re.search(r"[\w.]+@[\w.]+\.\w+", blob)
    assert not re.search(r"\b\d{3}[- ]\d{3}[- ]\d{4}\b", blob)
    assert json.loads((GOLD / "corpus.yaml").read_text())["contains_pii"] is False
    assert corpus.declared_chunks == len(corpus.recs)


def test_golden_cases_are_not_fitted_to_retrieval(cases: list[mr.GoldCase]) -> None:
    gold_less = {c.cls for c in cases if not c.gold_chunks}
    assert gold_less == {"out_of_scope", "acl"}
    assert all(c.gold_chunks for c in cases if c.cls in {"factual", "numeric", "multi_doc"})


def test_evaluate_is_deterministic() -> None:
    a = json.dumps(mr.evaluate(REPO_ROOT), sort_keys=True)
    assert a == json.dumps(mr.evaluate(REPO_ROOT), sort_keys=True)


def test_hard_zeros_and_report_sections() -> None:
    res = mr.evaluate(REPO_ROOT)
    assert res["hard_zero"] == {"tenant_leak": 0, "acl_leak": 0, "stale_retrieval": 0}
    assert res["splits"]["gate"] + res["splits"]["tune"] == res["n_cases"]
    for cell in res["classes"].values():
        assert {"n", "wilson95_low", "wilson95_high", "tune", "gate"} <= set(cell)
    assert len(res["golden_sha256"]) == 64


def test_leak_check_detects_a_dropped_tenant_filter(corpus: mr.Corpus) -> None:
    src = InMemorySource(corpus.recs, tokenize=mr.terms, drop=["tenant"])
    import asyncio

    cs = asyncio.run(
        src.fetch(
            "How many vacation days do full-time staff get per year?",
            (0.0,),
            tenant_id="acme",
            user_labels=corpus.roles["admin"],
            as_of=corpus.as_of,
        )
    )
    ids = [c.chunk.chunk_id for c in cs.children]
    got = violations("acme", corpus.roles["admin"], corpus.as_of, ids, corpus.recs)
    assert got["tenant_leak"] > 0


def test_contains_uses_word_boundaries() -> None:
    assert not mr.contains("within 14 days", "4")
    assert mr.contains("up to $180 per night", "180")
    assert mr.contains("Line Manager approves", "line manager")


def test_metric_math() -> None:
    assert mr._ndcg(["a", "b"], {"a"}) == 1.0
    assert mr._ndcg(["x", "a"], {"a"}) == pytest.approx(0.6309297, abs=1e-6)
    assert mr._ndcg([], {"a"}) == 0.0


def test_reranker_scores_in_unit_interval(corpus: mr.Corpus) -> None:
    rr = mr.LexicalReranker([r.text for r in corpus.recs])
    s = rr.score("What is the capital city of Australia?", corpus.recs[0].text)
    assert 0.0 <= s < 0.2
    assert rr.score("", "anything") == 0.0


def test_select_split_rejects_unknown(cases: list[mr.GoldCase]) -> None:
    with pytest.raises(ValueError):
        mr.select_split(cases, "dev")
    assert {c.split for c in mr.select_split(cases, "tune")} == {"tune"}


def test_tuning_reads_only_tune_split(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, cases: list[mr.GoldCase]
) -> None:
    seen: list[str] = []
    real = tune_rerank.run_cases

    def spy(corpus, subset, min_score):  # type: ignore[no-untyped-def]
        seen.extend(c.split for c in subset)
        return real(corpus, subset, min_score)

    monkeypatch.setattr(tune_rerank, "run_cases", spy)
    base = tune_rerank.run(REPO_ROOT)
    assert seen and set(seen) == {"tune"}
    # corrupt every gate case in a copy: the tuned value must not move
    root = tmp_path / "r"
    shutil.copytree(GOLD, root / TMP_GOLD)
    data = json.loads((root / TMP_GOLD / "smoke.yaml").read_text())
    for c in data["cases"]:
        if c["split"] == "gate":
            c["question"] = "zzz qqq"
            c["gold_chunks"] = []
    (root / TMP_GOLD / "smoke.yaml").write_text(json.dumps(data))
    assert tune_rerank.run(root)["rerank_min_score"] == base["rerank_min_score"]


def test_tune_rejects_gate_cases(corpus: mr.Corpus, cases: list[mr.GoldCase]) -> None:
    with pytest.raises(ValueError):
        tune_rerank.tune(corpus, cases)


def test_committed_tuning_matches_a_fresh_run() -> None:
    committed = json.loads((REPO_ROOT / mr.TUNING_FILE).read_text())
    fresh = tune_rerank.run(REPO_ROOT)
    assert committed == fresh and committed["split"] == "tune"
    assert committed["date"] == "2026-11-28"


def test_index_and_quarantine_metrics_hold() -> None:
    idx = metrics_data.index_metrics(REPO_ROOT)
    assert idx["metrics"]["row_parity_gap"] == 0 and idx["gate_passed"]
    assert idx["metrics"]["self_retrieval"] >= 0.98
    q = metrics_data.quarantine_metrics(REPO_ROOT)
    assert q["metrics"]["quarantine_fixtures"] == 1.0 and q["mismatches"] == []


def test_proposed_thresholds_cover_every_group() -> None:
    t = json.loads(ACTIVE_THRESHOLDS.read_text())
    groups = {k for k, v in t.items() if isinstance(v, dict)}
    need = {"retrieval", "hard_zero", "answer", "abstention", "agent"}
    need |= {"performance", "safety", "ingest", "index"}
    assert need <= groups
    assert t["_placeholder_date"] == "2026-11-28"
    assert t["retrieval"]["recall_at_5"] == 0.85 and t["retrieval"]["ndcg_at_10"] == 0.75
    assert "lexical_groundedness" in t["_pending_metrics"]


def test_check_proposed_modes() -> None:
    t = json.loads(ACTIVE_THRESHOLDS.read_text())
    report = json.loads((REPO_ROOT / "evals/results/latest.json").read_text())
    assert check.check_proposed(report, t, section_key()) == []
    bad = json.loads(json.dumps(report))
    bad[section_key()]["metrics"]["recall_at_5"] = 0.5
    del bad[section_key()]["metrics"]["ndcg_at_10"]
    errs = check.check_proposed(bad, t, section_key())
    assert any("recall_at_5" in e for e in errs) and any("ndcg_at_10" in e for e in errs)
    assert check.check_proposed({}, t, section_key())  # no proposed section


def test_default_check_ignores_the_proposed_section() -> None:
    assert check.main([]) == 0
    assert date.fromisoformat("2026-11-28")
