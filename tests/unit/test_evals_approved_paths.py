"""The harness works before and after the golden set is promoted, with no code change."""

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
from evals import check, run
from evals import metrics_retrieval as mr
from evals.lib import REPO_ROOT, golden_dir, inputs_hash, is_approved, section_key, thresholds_path

from tests.evals_paths import ACTIVE_GOLD, ACTIVE_THRESHOLDS, write_legacy_thresholds


def _tree(tmp_path: Path, promoted: bool) -> Path:
    ev = tmp_path / "evals"
    (ev / "suites").mkdir(parents=True)
    (ev / "results").mkdir()
    shutil.copy(REPO_ROOT / "evals/suites/smoke.jsonl", ev / "suites/smoke.jsonl")
    # always start from an unpromoted layout, whatever state the real tree is in
    write_legacy_thresholds(tmp_path)
    shutil.copy(ACTIVE_THRESHOLDS, ev / "thresholds.proposed.json")
    shutil.copytree(ACTIVE_GOLD, ev / "golden_proposed")
    shutil.copytree(REPO_ROOT / "evals/tuning", ev / "tuning")
    shutil.copytree(REPO_ROOT / "evals/fixtures", ev / "fixtures")
    shutil.copytree(REPO_ROOT / "data/corpus", tmp_path / "data/corpus")
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.py").write_text("x = 1\n")
    if promoted:
        (ev / "golden_proposed").rename(ev / "golden")
        shutil.copy(ev / "thresholds.proposed.json", ev / "thresholds.json")
        (ev / "APPROVED").write_text("approved\n")
    return tmp_path


def _report(root: Path) -> dict[str, Any]:
    return json.loads((root / "evals/results/latest.json").read_text())  # type: ignore[no-any-return]


def test_unpromoted_uses_proposed(tmp_path: Path) -> None:
    root = _tree(tmp_path, promoted=False)
    assert not is_approved(root)
    assert golden_dir(root) == root / "evals/golden_proposed"
    assert thresholds_path(root) == root / "evals/thresholds.proposed.json"
    assert section_key(root) == "proposed"


def test_golden_without_approved_marker_is_not_promoted(tmp_path: Path) -> None:
    root = _tree(tmp_path, promoted=True)
    (root / "evals/APPROVED").unlink()
    assert golden_dir(root).name == "golden_proposed"


def test_promoted_resolves_approved_paths(tmp_path: Path) -> None:
    root = _tree(tmp_path, promoted=True)
    assert is_approved(root)
    assert golden_dir(root) == root / "evals/golden"
    assert thresholds_path(root) == root / "evals/thresholds.json"
    assert section_key(root) == "approved"


def test_promoted_metrics_match_and_check_passes(tmp_path: Path) -> None:
    before = mr.evaluate(REPO_ROOT)
    root = _tree(tmp_path, promoted=True)
    after = mr.evaluate(root)
    assert after["metrics"] == before["metrics"] and after["cases"] == before["cases"]
    assert "thresholds_sha256" in after and "thresholds_proposed_sha256" not in after
    assert run.main(["--suite", "smoke", "--root", str(root)]) == 0
    rep = _report(root)
    assert "approved" in rep and "proposed" not in rep
    assert rep["approved"]["metrics"]["recall_at_5"] == before["metrics"]["recall_at_5"]
    assert check.main(["--root", str(root)]) == 0


def test_promoted_check_fails_below_threshold(tmp_path: Path) -> None:
    root = _tree(tmp_path, promoted=True)
    assert run.main(["--suite", "smoke", "--root", str(root)]) == 0
    thr_p = root / "evals/thresholds.json"
    thr = json.loads(thr_p.read_text())
    thr["retrieval"]["recall_at_5"] = 1.01
    thr_p.write_text(json.dumps(thr))
    assert run.main(["--suite", "smoke", "--root", str(root)]) == 0  # refresh inputs hash
    assert check.main(["--root", str(root)]) == 1


def test_promoted_check_fails_when_required_metric_missing(tmp_path: Path) -> None:
    root = _tree(tmp_path, promoted=True)
    assert run.main(["--suite", "smoke", "--root", str(root)]) == 0
    rep = _report(root)
    del rep["approved"]["metrics"]["mrr"]
    (root / "evals/results/latest.json").write_text(json.dumps(rep))
    assert check.main(["--root", str(root)]) == 1


def test_inputs_hash_tracks_active_dir_and_marker(tmp_path: Path) -> None:
    root = _tree(tmp_path, promoted=False)
    h0 = inputs_hash(root)
    (root / "evals/APPROVED").write_text("x\n")
    assert inputs_hash(root) != h0


def test_tune_reads_active_dir(tmp_path: Path) -> None:
    from evals import tune_rerank

    root = _tree(tmp_path, promoted=True)
    assert tune_rerank.golden_dir(root) == root / "evals/golden"


def test_unpromoted_run_keeps_proposed_key(tmp_path: Path) -> None:
    root = _tree(tmp_path, promoted=False)
    assert run.main(["--suite", "smoke", "--root", str(root)]) == 0
    rep = _report(root)
    assert "proposed" in rep and "approved" not in rep
    assert "thresholds_proposed_sha256" in rep["proposed"]
    assert check.main(["--root", str(root), "--proposed"]) == 0


@pytest.mark.parametrize("flag", [[], ["--proposed"]])
def test_promoted_cli_flags_pass(tmp_path: Path, flag: list[str]) -> None:
    root = _tree(tmp_path, promoted=True)
    assert run.main(["--suite", "smoke", "--root", str(root)]) == 0
    assert check.main(["--root", str(root), *flag]) == 0
