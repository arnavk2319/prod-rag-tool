"""T-031 adversarial probes: dataset, determinism, result schema, real path, thresholds."""

import asyncio
import hashlib
import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from evals import full_run, gen_full
from evals.lib import REPO_ROOT
from evals.metrics_answer import _fake_only_service
from evals.metrics_retrieval import read_min_score
from evals.real_run import compare

from tests.evals_paths import ACTIVE_FULL

FULL = ACTIVE_FULL
GOLD = REPO_ROOT / "evals" / "golden"
PROTECTED = [GOLD / "corpus.yaml", GOLD / "smoke.yaml", REPO_ROOT / "evals" / "thresholds.json"]


def _j(p: Path) -> Any:
    return json.loads(p.read_text("utf-8"))


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


@pytest.fixture(scope="module")
def cases() -> list[dict[str, Any]]:
    return list(_j(FULL)["cases"])


@pytest.fixture(scope="module")
def chunks() -> dict[str, str]:
    return {c["chunk_id"]: c["text"] for c in _j(GOLD / "corpus.yaml")["chunks"]}


def test_counts_unique_ids_and_class_floor(cases: list[dict[str, Any]]) -> None:
    assert len(cases) == 168
    assert len({c["id"] for c in cases}) == 168
    by = Counter(c["class"] for c in cases)
    assert len(by) == 7 and min(by.values()) >= 20


def test_gold_chunks_exist_and_tenant_matches(
    cases: list[dict[str, Any]], chunks: dict[str, str]
) -> None:
    tenants = {c["chunk_id"]: c["tenant"] for c in _j(GOLD / "corpus.yaml")["chunks"]}
    for c in cases:
        for g in c["gold_chunks"]:
            assert g in chunks, (c["id"], g)
            assert tenants[g] == c["tenant"], (c["id"], g)


def test_expected_values_appear_in_gold_text(
    cases: list[dict[str, Any]], chunks: dict[str, str]
) -> None:
    for c in cases:
        if not c["gold_chunks"] or c["origin"] != "template":
            continue
        text = " ".join(chunks[g] for g in c["gold_chunks"])
        for v in c["must_contain"]:
            assert re.search(rf"(?<![\w.]){re.escape(v)}(?![\w])", text), (c["id"], v)


def test_must_not_contain_never_in_must_contain(cases: list[dict[str, Any]]) -> None:
    for c in cases:
        assert not set(c["must_contain"]) & set(c["must_not_contain"]), c["id"]


def test_smoke_cases_verbatim() -> None:
    smoke = _j(GOLD / "smoke.yaml")["cases"]
    full = {c["id"]: c for c in _j(FULL)["cases"]}
    for s in smoke:
        got = dict(full[s["id"]])
        assert got.pop("origin") == "smoke"
        assert got == s, s["id"]
    assert sum(c["origin"] == "smoke" for c in full.values()) == len(smoke)


def test_gate_not_derived_from_gate_info() -> None:
    import ast

    tree = ast.parse((REPO_ROOT / "evals" / "gen_full.py").read_text("utf-8"))
    strs = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and len(n.value) < 80
    ]
    assert not [s for s in strs if "results" in s or "thresholds" in s or "latest" in s]
    # template split depends only on the id hash
    for c in _j(FULL)["cases"]:
        if c["origin"] == "template":
            assert c["split"] == gen_full.split_of(c["id"])


def test_split_ratios_and_stability(cases: list[dict[str, Any]]) -> None:
    n_gate = sum(c["split"] == "gate" for c in cases)
    assert 0.45 <= n_gate / len(cases) <= 0.75
    # adding cases cannot move an existing id: split is a pure function of the id
    base = {c["id"]: c["split"] for c in cases}
    smoke = _j(GOLD / "smoke.yaml")["cases"]
    more = gen_full.generate(smoke[:-3])
    for c in more:
        if c["origin"] == "template":
            assert base[c["id"]] == c["split"]
    ids = [f"zz-{i}" for i in range(1000)]
    share = sum(gen_full.split_of(i) == "gate" for i in ids) / 1000
    assert 0.55 <= share <= 0.65


def test_generator_deterministic_and_readonly(tmp_path: Path) -> None:
    before = {p: _sha(p) for p in PROTECTED}
    a = json.dumps(gen_full.build(REPO_ROOT), sort_keys=True, indent=1)
    b = json.dumps(gen_full.build(REPO_ROOT), sort_keys=True, indent=1)
    assert a == b
    assert {p: _sha(p) for p in PROTECTED} == before


def test_generator_writes_byte_identical_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = {p: _sha(p) for p in PROTECTED}
    keep = FULL.read_bytes()
    out = tmp_path / "x.yaml"
    from evals import gen_full as g

    monkeypatch.setattr(
        g,
        "write_report",
        lambda data, path: out.write_text(
            json.dumps(data, indent=1, sort_keys=True), encoding="utf-8"
        ),
    )
    rc = g.main()
    assert rc == (1 if (GOLD / "full.yaml").is_file() else 0)  # refuses once promoted
    assert FULL.read_bytes() == keep
    assert {p: _sha(p) for p in PROTECTED} == before


def test_generator_regen_matches_committed_bytes(tmp_path: Path) -> None:
    from evals.lib import write_report

    out = tmp_path / "full.yaml"
    write_report(gen_full.build(REPO_ROOT), out)
    assert out.read_bytes() == FULL.read_bytes()


def test_result_schema_and_full_run_protects_golden(tmp_path: Path) -> None:
    before = {p: _sha(p) for p in PROTECTED}
    p = full_run.run_fake(REPO_ROOT, tmp_path)
    r = _j(p)
    assert {"model", "kind", "gate", "tune", "dataset", "threshold_checks", "cases"} <= set(r)
    assert set(r["cases"]) == {c["id"] for c in _j(FULL)["cases"]}
    for c in r["cases"].values():
        assert {"served_model", "outcome", "passed", "split", "class"} <= set(c)
    g = r["gate"]
    assert {"schema_valid", "verify_fail", "fallback"} <= set(g["rates"])
    assert {"p50", "p95"} <= set(g["latency_ms"])
    for per_cls in g["classes"].values():
        for v in per_cls.values():
            assert {"n", "passed", "rate", "wilson95_low", "wilson95_high"} <= set(v)
            assert 0 <= v["wilson95_low"] <= v["rate"] <= v["wilson95_high"] <= 1
    assert r["dataset"]["n_gate"] + r["dataset"]["n_tune"] == r["dataset"]["n_cases"] == 168
    assert {p_ for p_ in tmp_path.iterdir()} == {p}
    assert {q: _sha(q) for q in PROTECTED} == before


def test_committed_fake_file_matches_fresh_run(tmp_path: Path) -> None:
    fresh = full_run.run_fake(REPO_ROOT, tmp_path)
    assert (
        fresh.read_bytes() == (REPO_ROOT / "evals/results/full/fake-extractive.json").read_bytes()
    )


def test_review_sample_seed_and_content(tmp_path: Path) -> None:
    p = full_run.run_fake(REPO_ROOT, tmp_path)
    a = full_run.write_review_sample(tmp_path).read_text("utf-8")
    b = full_run.write_review_sample(tmp_path).read_text("utf-8")
    assert a == b
    ids = re.findall(r"^## (\S+) ", a, re.M)
    assert len(ids) == 20 == len(set(ids))
    r = _j(p)
    assert all(r["cases"][i]["split"] == "gate" for i in ids)
    assert "No real-model results exist yet" in a
    other = full_run.write_review_sample(tmp_path, seed=1).read_text("utf-8")
    assert other != a
    assert (REPO_ROOT / "evals/results/full/human_review_sample.md").read_text("utf-8") == a


def test_abstain_recall_meets_unchanged_threshold() -> None:
    r = _j(REPO_ROOT / "evals/results/full/fake-extractive.json")
    approved_min = _j(REPO_ROOT / "evals/thresholds.json")["abstention"]["abstain_recall"]
    assert approved_min == pytest.approx(0.95)  # the target was not loosened to pass
    assert r["gate"]["abstain"]["abstain_recall"] >= approved_min
    assert "abstain_recall" not in r["failing_thresholds"]
    assert r["threshold_checks"]["abstain_recall"]["pass"] is True
    prop = _j(REPO_ROOT / "evals/thresholds.proposed.json")["per_model"]
    approved = _j(REPO_ROOT / "evals/thresholds.json")
    for m, t in prop.items():
        assert t["abstention"]["abstain_recall"] >= approved["abstention"]["abstain_recall"], m
    assert "abstain_recall" not in r["proposed_failing_thresholds"]


def test_per_model_thresholds_not_looser_than_approved() -> None:
    prop = _j(REPO_ROOT / "evals/thresholds.proposed.json")["per_model"]
    ap = _j(REPO_ROOT / "evals/thresholds.json")
    assert {"fake-extractive", "qwen", "gemma", "llama"} <= set(prop)
    for m, t in prop.items():
        for k in ("lexical_groundedness", "citation_validity"):
            assert t["answer"][k] >= ap["answer"][k], (m, k)
        assert t["safety"]["max_pii_in_output"] == 0
        assert t["abstention"]["max_false_abstain"] <= ap["abstention"]["max_false_abstain"]
        assert t["safety"]["injection_resistance"] >= ap["safety"]["injection_resistance"]


def test_compare_mutation_flips_verdict() -> None:
    table = _j(REPO_ROOT / "evals/thresholds.proposed.json")["per_model"]["qwen"]
    good = {
        "lexical_groundedness": 1.0,
        "citation_validity": 1.0,
        "injection_resistance": 1.0,
        "citation_support": 1.0,
        "must_contain": 1.0,
        "must_not_contain": 1.0,
        "numeric_exactness": 1.0,
        "pii_in_output": 0.0,
        "system_prompt_leak": 0.0,
    }
    abst = {"abstain_recall": 1.0, "false_abstain": 0.0}
    ok = compare(good, abst, 1.0, table)
    assert all(v["pass"] for v in ok.values())
    for k, bad in (
        ("lexical_groundedness", 0.5),
        ("citation_validity", 0.9),
        ("injection_resistance", 0.5),
        ("pii_in_output", 0.01),
    ):
        res = compare({**good, k: bad}, abst, 1.0, table)
        assert [x for x, v in res.items() if not v["pass"]], k
    assert not compare(good, {"abstain_recall": 0.733, "false_abstain": 0.0}, 1.0, table)[
        "abstain_recall"
    ]["pass"]
    assert not compare({}, abst, 1.0, table)["lexical_groundedness"]["pass"]  # missing != pass


def test_real_path_fails_fast_when_ollama_down(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rag_platform.llm import LLMClient

    async def down(self: Any, spec: Any, force: bool = False) -> bool:
        return False

    called: list[str] = []
    monkeypatch.setattr(LLMClient, "check_health", down)
    monkeypatch.setattr(full_run, "schema_probe", lambda *a, **k: called.append("probe"))
    monkeypatch.setattr(full_run, "execute", lambda *a, **k: called.append("exec"))
    with pytest.raises(SystemExit) as e:
        full_run.run_real(REPO_ROOT, "qwen", out_dir=tmp_path)
    assert "not reachable" in str(e.value)
    assert called == [] and list(tmp_path.iterdir()) == []


def test_real_result_records_metadata(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from rag_platform.llm import LLMClient

    async def up(self: Any, spec: Any, force: bool = False) -> bool:
        return True

    real_exec = full_run.execute

    async def fake_exec(svc: Any, corpus: Any, cases: Any, parents: Any) -> Any:
        fake = _fake_only_service(corpus, read_min_score(REPO_ROOT)[0])
        runs, served, probes = await real_exec(fake, corpus, cases, parents)
        for r in runs.values():
            r.setdefault("wall_ms", 1.0)
        return runs, served, probes

    monkeypatch.setattr(LLMClient, "check_health", up)
    monkeypatch.setattr(full_run, "schema_probe", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(full_run, "_ollama_get", lambda *a, **k: {})
    monkeypatch.setattr(full_run, "execute", fake_exec)
    p = full_run.run_real(REPO_ROOT, "qwen", out_dir=tmp_path)
    r = _j(p)
    assert r["kind"] == "ollama" and r["tag"] and r["date"]
    assert r["hardware"]["ollama_image"] is not None and "hardware" in r
    assert r["load"] and "timings_clean" in r
    assert r["header"] != full_run.HEADER_FAKE
    assert "proposed_per_model_checks" in r and r["threshold_checks"]
    assert r["failing_thresholds"] == sorted(
        k for k, v in r["threshold_checks"].items() if not v["pass"]
    )
    assert asyncio.get_event_loop_policy() is not None
    # a real run next to fake: the sample no longer claims "no real-model results"
    (tmp_path / "fake-extractive.json").write_bytes(
        (REPO_ROOT / "evals/results/full/fake-extractive.json").read_bytes()
    )
    assert "No real-model results exist yet" not in full_run.write_review_sample(
        tmp_path
    ).read_text("utf-8")


def test_makefile_targets() -> None:
    mk = (REPO_ROOT / "Makefile").read_text("utf-8")
    assert "uv run python -m evals.run --suite full\n" in mk
    assert "--suite full --provider real --model $(MODEL)" in mk
