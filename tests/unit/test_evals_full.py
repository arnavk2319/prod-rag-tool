import json
from pathlib import Path

from evals import full_run, gen_full
from evals.lib import REPO_ROOT
from evals.metrics_retrieval import CLASSES, load_cases, load_corpus

from tests.evals_paths import ACTIVE_FULL


def test_full_yaml_matches_generator_and_shape() -> None:
    p = ACTIVE_FULL
    assert json.loads(p.read_text("utf-8")) == json.loads(
        json.dumps(gen_full.build(REPO_ROOT), sort_keys=True)
    )
    cases = load_cases(p, load_corpus(REPO_ROOT / "evals" / "golden" / "corpus.yaml"))
    assert 150 <= len(cases) <= 200
    for k in CLASSES:
        assert sum(c.cls == k for c in cases) >= 20
    assert {c.split for c in cases} == {"gate", "tune"}


def test_split_rule_is_id_only() -> None:
    assert gen_full.split_of("g-num-01") == gen_full.split_of("g-num-01")
    assert {gen_full.split_of(f"x{i}") for i in range(50)} == {"gate", "tune"}


def test_fake_run_reproducible_and_sample(tmp_path: Path) -> None:
    a = full_run.run_fake(REPO_ROOT, tmp_path / "a")
    b = full_run.run_fake(REPO_ROOT, tmp_path / "b")
    assert a.read_bytes() == b.read_bytes()
    r = json.loads(a.read_text("utf-8"))
    assert r["model"] == "fake-extractive" and "date" not in r
    assert all("served_model" in c for c in r["cases"].values())
    assert r["gate"]["classes"]["lexical_groundedness"]
    s = full_run.write_review_sample(a.parent).read_text("utf-8")
    assert s.count("\n## ") == 20 and "No real-model results exist yet" in s
