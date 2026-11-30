"""Hard-zero leak metrics: clean run is zero, each injected leak is counted, `evals.check` fails.

No database: the harness runs the real RetrievalService over an in-memory source.
"""

import json
import shutil
from functools import partial
from pathlib import Path

import pytest
from evals import check, metrics_leak, run
from evals.lib import REPO_ROOT
from tests.evals_paths import write_legacy_thresholds

KEYS = ("acl_leak", "tenant_leak", "stale_retrieval")


@pytest.fixture()
def env(tmp_path: Path) -> Path:
    (tmp_path / "evals" / "suites").mkdir(parents=True)
    (tmp_path / "evals" / "results").mkdir()
    shutil.copy(REPO_ROOT / "evals/suites/smoke.jsonl", tmp_path / "evals/suites/smoke.jsonl")
    write_legacy_thresholds(tmp_path)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_text("x = 1\n")
    return tmp_path


def _hz(root: Path) -> dict[str, int]:
    return json.loads((root / "evals/results/latest.json").read_text())["hard_zero"]  # type: ignore[no-any-return]


def test_clean_corpus_is_zero_and_deterministic() -> None:
    first = metrics_leak.evaluate()
    assert first == {k: 0 for k in KEYS} and metrics_leak.evaluate() == first


@pytest.mark.parametrize(
    ("flag", "metric"),
    [
        ("enforce_tenant", "tenant_leak"),
        ("enforce_acl", "acl_leak"),
        ("enforce_dates", "stale_retrieval"),
    ],
)
def test_each_injected_leak_is_counted(flag: str, metric: str) -> None:
    got = metrics_leak.evaluate(partial(metrics_leak.InMemorySource, **{flag: False}))
    assert got[metric] > 0, got


@pytest.mark.parametrize("pred", sorted(metrics_leak.PREDICATES | {"tenant"}))
def test_dropping_any_single_predicate_is_detected(pred: str) -> None:
    got = metrics_leak.evaluate(partial(metrics_leak.InMemorySource, drop=[pred]))
    assert any(got[k] > 0 for k in KEYS), (pred, got)


def test_unknown_predicate_name_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown"):
        metrics_leak.InMemorySource(drop=["nope"])


def test_metrics_appear_in_report_as_hard_zero(env: Path) -> None:
    assert run.main(["--suite", "smoke", "--root", str(env)]) == 0
    hz = _hz(env)
    assert all(hz[k] == 0 for k in KEYS)
    assert check.main(["--root", str(env)]) == 0


@pytest.mark.parametrize("flag", ["enforce_tenant", "enforce_acl", "enforce_dates"])
def test_injected_leak_makes_check_fail(
    env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], flag: str
) -> None:
    monkeypatch.setattr(
        metrics_leak, "InMemorySource", partial(metrics_leak.InMemorySource, **{flag: False})
    )
    assert run.main(["--suite", "smoke", "--root", str(env)]) == 0
    assert any(v > 0 for k, v in _hz(env).items() if k in KEYS)
    assert check.main(["--root", str(env)]) == 1  # non-zero exit = the gate fails
    assert "hard-zero" in capsys.readouterr().err


def test_check_fails_when_leak_metrics_are_not_reported(env: Path) -> None:
    assert run.main(["--suite", "smoke", "--root", str(env)]) == 0
    p = env / "evals/results/latest.json"
    rep = json.loads(p.read_text())
    del rep["hard_zero"]["tenant_leak"]
    p.write_text(json.dumps(rep))
    assert check.main(["--root", str(env)]) == 1
