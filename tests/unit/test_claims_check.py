"""claims_check: one negative fixture per rule, plus a clean pass."""

import subprocess
from pathlib import Path

from tools import claims_check as cc

REPORT_OK = (
    "Hardware: Apple M2 laptop. Date: 2026-11-01. Dataset: synthetic corpus.\np95 is 120 ms\n"
)


def _repo(tmp_path: Path, readme: str, extra: dict[str, str] | None = None) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "README.md").write_text(readme, encoding="utf-8")
    for rel, body in (extra or {}).items():
        f = tmp_path / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(body, encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)  # noqa: S607
    return tmp_path


def _run(root: Path, private: Path | None = None) -> tuple[list[str], list[str]]:
    return cc.run(root, private or root / "no-private")


def test_clean_repo_passes_and_private_rules_skip_with_note(tmp_path: Path) -> None:
    root = _repo(tmp_path, "# T\nPlain text.\n")
    errs, notes = _run(root)
    assert errs == []
    assert any("evidence-map" in n for n in notes) and any("done-ticket" in n for n in notes)


def test_readme_number_without_report_link_fails(tmp_path: Path) -> None:
    errs, _ = _run(_repo(tmp_path, "Latency p95 is 120 ms.\n"))
    assert any("no link to a committed report" in e for e in errs)


def test_readme_number_missing_from_report_fails(tmp_path: Path) -> None:
    root = _repo(tmp_path, "Latency is 999 ms ([report](docs/r.md)).\n", {"docs/r.md": REPORT_OK})
    errs, _ = _run(root)
    assert any("'999 ms' not found" in e for e in errs)


def test_readme_number_matching_report_passes(tmp_path: Path) -> None:
    root = _repo(tmp_path, "Latency is 120 ms ([report](docs/r.md)).\n", {"docs/r.md": REPORT_OK})
    assert _run(root)[0] == []


def test_report_lacking_hardware_date_dataset_fails(tmp_path: Path) -> None:
    root = _repo(tmp_path, "Latency is 120 ms ([r](docs/r.md)).\n", {"docs/r.md": "p95 120 ms\n"})
    errs, _ = _run(root)
    for label in ("hardware", "date", "dataset"):
        assert any(f"no {label}" in e for e in errs)


def test_overclaim_flagged_unless_limit_sentence(tmp_path: Path) -> None:
    bad = _repo(tmp_path / "a", "It is production-ready.\n")
    assert any("overclaim" in e for e in _run(bad)[0])
    ok = _repo(tmp_path / "b", "It is not production-ready; single node only.\n")
    assert _run(ok)[0] == []


def test_placeholder_text_in_readme_and_docs_fails(tmp_path: Path) -> None:
    root = _repo(
        tmp_path, "TODO write this\n", {"docs/a.md": "Name: <...>\n", "docs/b.md": "TBD\n"}
    )
    errs, _ = _run(root)
    assert sum("placeholder" in e for e in errs) == 3


def test_private_path_reference_fails(tmp_path: Path) -> None:
    root = _repo(tmp_path, "ok\n", {"docs/x.md": "see .planning/spec.md\n"})
    errs, _ = _run(root)
    assert any("private path referenced" in e and "docs/x.md" in e for e in errs)
    # allowed locations do not trip it
    root2 = _repo(
        tmp_path / "c",
        "ok\n",
        {"tests/unit/test_status_doc.py": "'CLAUDE.md'\n", ".dockerignore": ".claude/\n"},
    )
    assert _run(root2)[0] == []


EMAP = """| D | Claim | Proof | Level | Status | Limit | T |
| --- | --- | --- | --- | --- | --- | --- |
{rows}
"""


def _emap(tmp_path: Path, rows: str, files: dict[str, str] | None = None) -> list[str]:
    root = _repo(tmp_path, "ok\n", files)
    priv = tmp_path / "priv"
    priv.mkdir()
    (priv / "evidence-map.md").write_text(EMAP.format(rows=rows), encoding="utf-8")
    return _run(root, priv)[0]


def test_evidence_map_missing_artifact_fails(tmp_path: Path) -> None:
    errs = _emap(tmp_path, "| A | c | `docs/missing.md` | E2 | built | x | |")
    assert any("missing artifact docs/missing.md" in e for e in errs)


def test_evidence_map_missing_test_id_fails(tmp_path: Path) -> None:
    files = {"tests/test_a.py": "def test_real():\n    pass\n"}
    errs = _emap(
        tmp_path,
        "| A | c | `tests/test_a.py::test_nope`, `test_gone` | E3 | verified | x | |",
        files,
    )
    assert any("missing test tests/test_a.py::test_nope" in e for e in errs)
    assert any("missing test test_gone" in e for e in errs)


def test_evidence_map_existing_artifacts_and_planned_rows_pass(tmp_path: Path) -> None:
    files = {"tests/test_a.py": "def test_real():\n    pass\n"}
    rows = (
        "| A | c | `tests/test_a.py::test_real`, `test_real` | E3 | built | x | |\n"
        "| A | d | `docs/nothing.md` | E2 | planned | x | |"
    )
    assert _emap(tmp_path, rows, files) == []


def test_evidence_map_e1_must_be_labelled_designed_not_built(tmp_path: Path) -> None:
    errs = _emap(tmp_path, "| A | multi-region | `docs/a.md` | E1 | planned | none | |")
    assert any("E1 item not labelled" in e for e in errs)
    ok = _emap(
        tmp_path / "z", "| A | multi-region | `docs/a.md` | E1 | planned | designed, not built | |"
    )
    assert ok == []


def test_done_ticket_placeholder_fails_open_ticket_ignored(tmp_path: Path) -> None:
    root = _repo(tmp_path, "ok\n")
    priv = tmp_path / "priv"
    (priv / "tickets").mkdir(parents=True)
    (priv / "tickets" / "T-1.md").write_text("status: done\nTODO later\n", encoding="utf-8")
    (priv / "tickets" / "T-2.md").write_text("status: approved\nTODO later\n", encoding="utf-8")
    errs, _ = _run(root, priv)
    assert len([e for e in errs if "done ticket" in e]) == 1 and "T-1.md" in errs[0]


def test_main_exit_codes(tmp_path: Path) -> None:
    good = _repo(tmp_path / "g", "ok\n")
    assert cc.main(["--root", str(good)]) == 0
    bad = _repo(tmp_path / "b", "TBD\n")
    assert cc.main(["--root", str(bad)]) == 1


def _num_errs(tmp_path: Path, claim: str, report_line: str) -> list[str]:
    body = "Hardware: Apple laptop. Date: 2026-11-01. Dataset: corpus.\n" + report_line + "\n"
    root = _repo(tmp_path, f"Result {claim} ([r](docs/r.md)).\n", {"docs/r.md": body})
    return _run(root)[0]


def test_number_needs_token_boundaries_and_unit(tmp_path: Path) -> None:
    assert any("not found" in e for e in _num_errs(tmp_path / "a", "95%", "value 1950 here"))
    assert any("not found" in e for e in _num_errs(tmp_path / "b", "12 ms", "12 tokens used"))
    assert any("not found" in e for e in _num_errs(tmp_path / "c", "$0.01", "cost $0 per call"))
    assert any("not found" in e for e in _num_errs(tmp_path / "d", "5 s", "15 s"))
    assert _num_errs(tmp_path / "e", "95%", "recall 95% on gate") == []
    assert _num_errs(tmp_path / "f", "$0.01", "cost $0.01 per call") == []


def test_wider_metric_formats_are_detected(tmp_path: Path) -> None:
    for claim in ("1.2 seconds", "3x", "recall 0.91", "2 minutes", "1,5 s"):
        root = _repo(tmp_path / claim.replace(" ", "_"), f"We got {claim} here.\n")
        assert any("no link" in e for e in _run(root)[0]), claim
    errs = _num_errs(tmp_path / "dc", "1,5 s", "took 5 s")
    assert any("'1,5 s' not found" in e for e in errs)


def test_loose_limit_words_do_not_exempt_overclaims(tmp_path: Path) -> None:
    for i, text in enumerate(
        [
            "It is production-ready, only 5 min to deploy.\n",
            "No setup needed, production-ready.\n",
            "It scales to millions, without effort.\n",
            "Production-\nready on a laptop.\n",
            "```\nscales to 1M users\n```\n",
        ]
    ):
        assert any("overclaim" in e for e in _run(_repo(tmp_path / str(i), text))[0]), text


def test_explicit_negation_or_limits_label_exempts(tmp_path: Path) -> None:
    for i, text in enumerate(
        [
            "It is not production-ready.\n",
            "This does not claim to be production-ready.\n",
            "Not yet production-ready.\n",
            "Limits: scales to one node only.\n",
        ]
    ):
        assert _run(_repo(tmp_path / str(i), text))[0] == [], text


def test_private_ref_under_tests_is_caught_but_named_files_allowed(tmp_path: Path) -> None:
    root = _repo(tmp_path, "ok\n", {"tests/fixtures/x.json": '{"a": ".planning/spec.md"}\n'})
    errs, _ = _run(root)
    assert any("tests/fixtures/x.json" in e for e in errs)
    ok = _repo(tmp_path / "ok", "ok\n", {"tests/unit/test_readme.py": "'CLAUDE.md'\n"})
    assert _run(ok)[0] == []


def test_explicit_missing_private_path_fails(tmp_path: Path) -> None:
    root = _repo(tmp_path, "ok\n")
    assert cc.main(["--root", str(root), "--private", str(tmp_path / "typo")]) == 2
