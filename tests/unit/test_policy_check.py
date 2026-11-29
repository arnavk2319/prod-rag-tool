"""policy_check hardening: renames/deletions, known_flips reasons, loosened thresholds."""

import io
import sys

import pytest
from evals import policy_check as pc

OLD = {
    "_s": "x",
    "retrieval": {"recall_at_5": 0.85, "max_p95": 100},
    "answer": {"p95_latency_s": 8},
}


def test_deleting_approved_threshold_or_golden_fails() -> None:
    assert pc.violations(["D\tevals/thresholds.json"])
    assert pc.violations(["D\tevals/golden/smoke.yaml"])
    assert not pc.violations(["D\tevals/golden_proposed/x.yaml"])


def test_rename_away_of_approved_file_fails_even_into_proposed() -> None:
    errs = pc.violations(["R100\tevals/golden/a.yaml\tevals/golden_proposed/a.yaml"])
    assert errs and "evals/golden/a.yaml" in errs[0]
    assert not pc.violations(["R100\tevals/golden_proposed/a.yaml\tdocs/a.yaml"])


def test_plain_paths_still_work_and_edit_with_src_still_fails() -> None:
    assert pc.violations(["M\tevals/thresholds.json", "M\tsrc/a.py"])
    assert not pc.violations(["M\tsrc/a.py"])


def test_known_flips_without_reason_fails() -> None:
    assert pc.flips_without_reason("[]\n") == []
    assert pc.flips_without_reason("- case_a  # flaky tie, approved by owner\n") == []
    assert pc.flips_without_reason("- id: case_a\n  reason: tie-break change\n") == []
    assert pc.flips_without_reason("- case_a\n- id: case_b\n") == ["case_a", "case_b"]
    assert pc.violations([], known_flips_text="- case_a\n")


def test_loosened_thresholds_fixture_diffs() -> None:
    lower = {"retrieval": {"recall_at_5": 0.8, "max_p95": 100}, "answer": {"p95_latency_s": 8}}
    assert pc.loosened_thresholds(OLD, lower) == ["retrieval.recall_at_5 (0.85 -> 0.8)"]
    higher_cap = {
        "retrieval": {"recall_at_5": 0.85, "max_p95": 120},
        "answer": {"p95_latency_s": 9},
    }
    assert len(pc.loosened_thresholds(OLD, higher_cap)) == 2
    removed = {"retrieval": {"recall_at_5": 0.85}, "answer": {"p95_latency_s": 8}}
    assert pc.loosened_thresholds(OLD, removed) == ["retrieval.max_p95 (removed)"]
    tighter = {"retrieval": {"recall_at_5": 0.9, "max_p95": 90}, "answer": {"p95_latency_s": 7}}
    assert pc.loosened_thresholds(OLD, tighter) == []


def test_loosening_with_src_change_reported_only_alongside_code() -> None:
    lower = {"retrieval": {"recall_at_5": 0.5, "max_p95": 100}, "answer": {"p95_latency_s": 8}}
    errs = pc.violations(["src/a.py"], old_thresholds=OLD, new_thresholds=lower)
    assert any("loosened" in e for e in errs)
    assert not pc.violations(["docs/a.md"], old_thresholds=OLD, new_thresholds=lower)


def test_stdin_main_accepts_status_lines(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("D\tevals/thresholds.json\n"))
    assert pc.main([]) == 1
    monkeypatch.setattr(sys, "stdin", io.StringIO("M\tdocs/a.md\n"))
    assert pc.main([]) == 0


def test_type_change_of_approved_file_is_like_delete() -> None:
    assert pc.violations(["T\tevals/golden/a.yaml"])


def test_new_nested_entry_weaker_than_siblings_is_loosening() -> None:
    old = {"per_model": {"qwen": {"recall": 0.9, "max_p95": 100}}}
    weak = {"per_model": {"qwen": {"recall": 0.9, "max_p95": 100}, "new": {"recall": 0.5}}}
    assert pc.loosened_thresholds(old, weak) == [
        "per_model.new.recall (new entry 0.5 vs sibling 0.9)"
    ]
    slow = {"per_model": {"qwen": {"recall": 0.9, "max_p95": 100}, "n": {"max_p95": 500}}}
    assert len(pc.loosened_thresholds(old, slow)) == 1
    ok = {"per_model": {"qwen": {"recall": 0.9, "max_p95": 100}, "n": {"recall": 0.95}}}
    assert pc.loosened_thresholds(old, ok) == []
    with_default = {"m": {"default": {"recall": 0.8}, "a": {"recall": 0.99}}}
    more = {"m": {**with_default["m"], "b": {"recall": 0.7}}}
    assert pc.loosened_thresholds(with_default, more) == [
        "m.b.recall (new entry 0.7 vs sibling 0.8)"
    ]


def _git_repo(tmp_path, thresholds: str | None, work: str | None):
    import subprocess

    tmp_path.mkdir(parents=True, exist_ok=True)

    def g(*a: str) -> None:
        subprocess.run(  # noqa: S603
            ["git", "-c", "user.email=a@b", "-c", "user.name=t", *a],  # noqa: S607
            cwd=tmp_path,
            check=True,
            capture_output=True,
        )  # noqa: S603,S607

    g("init", "-q")
    (tmp_path / "evals").mkdir()
    (tmp_path / "x").write_text("x")
    if thresholds is not None:
        (tmp_path / "evals/thresholds.json").write_text(thresholds)
    g("add", "-A")
    g("commit", "-qm", "base")
    if work is not None:
        (tmp_path / "evals/thresholds.json").write_text(work)
    return tmp_path


def test_thresholds_pair_ok_and_skip_when_absent_at_base(tmp_path, capsys) -> None:
    root = _git_repo(tmp_path / "a", '{"r": {"a": 1}}', '{"r": {"a": 2}}')
    pair, err = pc._thresholds_pair("HEAD", root)
    assert err is None and pair == ({"r": {"a": 1}}, {"r": {"a": 2}})
    root = _git_repo(tmp_path / "b", None, '{"r": {}}')
    assert pc._thresholds_pair("HEAD", root) == (None, None)
    assert "loosening rule skipped" in capsys.readouterr().err


def test_thresholds_pair_errors_fail_closed(tmp_path) -> None:
    root = _git_repo(tmp_path / "a", '{"r": 1}', "{broken")
    assert pc._thresholds_pair("HEAD", root)[1]
    root = _git_repo(tmp_path / "b", '{"r": 1}', "[1]")
    assert pc._thresholds_pair("HEAD", root)[1]
    root = _git_repo(tmp_path / "c", "{not json", '{"r": 1}')
    assert pc._thresholds_pair("HEAD", root)[1]
    root = _git_repo(tmp_path / "d", '{"r": 1}', None)
    assert "not a commit" in (pc._thresholds_pair("nope-ref", root)[1] or "")


def test_main_exits_2_on_threshold_parse_error(tmp_path) -> None:
    root = _git_repo(tmp_path, '{"r": 1}', "{broken")
    assert pc.main(["--base", "HEAD", "--repo", str(root)]) == 2
