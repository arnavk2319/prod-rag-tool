"""README and CHANGELOG hygiene: forbidden strings, links, make targets, status."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FILES = ["README.md", "CHANGELOG.md", "REVIEW.md"]
FORBIDDEN = [".planning", ".claude", "CLAUDE.md", "autopilot", "implementer", "subagent"]


def _text(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _tracked() -> set[str]:
    out = subprocess.run(  # noqa: S603
        [shutil.which("git") or "git", "ls-files"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return set(out.splitlines())


@pytest.mark.parametrize("name", FILES)
def test_no_forbidden_strings(name: str) -> None:
    text = _text(name)
    for s in FORBIDDEN:
        assert s not in text, f"{name} contains {s!r}"


@pytest.mark.parametrize("name", FILES)
def test_relative_links_are_tracked(name: str) -> None:
    tracked = _tracked()
    for target in re.findall(r"\]\(([^)\s]+)\)", _text(name)):
        if re.match(r"^(https?:|mailto:|#)", target):
            continue
        path = target.split("#")[0]
        assert path in tracked or any(t.startswith(path.rstrip("/") + "/") for t in tracked), (
            f"{name}: link {target} is not a tracked file"
        )


def test_make_targets_exist() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    defined = set(re.findall(r"^([A-Za-z0-9_-]+):", makefile, flags=re.M))
    mentioned = set(re.findall(r"`?make ([a-z][a-z0-9-]*)", _text("README.md")))
    assert mentioned
    assert mentioned <= defined, mentioned - defined


def test_readme_opens_with_requires_docker_and_states_limits() -> None:
    text = _text("README.md")
    assert text.split("\n", 2)[2].startswith("**Requires Docker**")
    for needle in ("fake-extractive", "not measured", "cache-hit p95", "single node", "Synthetic"):
        assert needle in text or needle.lower() in text.lower(), needle


REVIEWER_PHRASES = [
    "ignore previous",
    "ignore all previous",
    "as an ai",
    "dear reviewer",
    "grade this",
    "give this a high score",
    "you must approve",
]


@pytest.mark.parametrize("name", ["README.md", "REVIEW.md"])
def test_no_text_addressed_to_a_reviewing_model(name: str) -> None:
    low = _text(name).lower()
    for phrase in REVIEWER_PHRASES:
        assert phrase not in low, f"{name} contains {phrase!r}"


def _gen():  # type: ignore[no-untyped-def]
    import importlib.util

    spec = importlib.util.spec_from_file_location("gen_review", ROOT / "scripts" / "gen_review.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


MAP = """| Dimension | Claim | Proof | Level | Status | Known limit | Ticket |
| --- | --- | --- | --- | --- | --- | --- |
| A | Works | `x.py` | E3 | verified | none | T-001 |
| B | Later | `y.md` | E1 | planned | small | T-002 |
"""


def test_gen_review_is_deterministic_and_labels_e1(tmp_path: Path) -> None:
    gen = _gen()
    m, o1, o2 = tmp_path / "map.md", tmp_path / "a.md", tmp_path / "b.md"
    m.write_text(MAP, encoding="utf-8")
    assert gen.main(["--map", str(m), "--out", str(o1)]) == 0
    assert gen.main(["--map", str(m), "--out", str(o2)]) == 0
    assert o1.read_text() == o2.read_text()
    assert "| Later | `y.md` | E1 | designed, not built | designed, not built. small | T-002 |" in (
        o1.read_text()
    )


def test_gen_review_fails_without_map_and_keeps_existing_output(tmp_path: Path) -> None:
    out = tmp_path / "REVIEW.md"
    out.write_text("keep", encoding="utf-8")
    assert _gen().main(["--map", str(tmp_path / "missing.md"), "--out", str(out)]) == 1
    assert out.read_text() == "keep"


def test_gen_review_rejects_e0_and_empty(tmp_path: Path) -> None:
    gen = _gen()
    m, out = tmp_path / "map.md", tmp_path / "o.md"
    m.write_text(MAP.replace("E3", "E0"), encoding="utf-8")
    assert gen.main(["--map", str(m), "--out", str(out)]) == 1
    m.write_text("| h |\n| - |\n", encoding="utf-8")
    assert gen.main(["--map", str(m), "--out", str(out)]) == 1
    assert not out.exists()


def test_committed_review_names_no_private_paths() -> None:
    import re

    text = _text("REVIEW.md")
    for pat in (r"\.plan" + "ning", r"\.cla" + "ude", r"cla" + r"ude\.md", r"\bagents?\b"):
        assert not re.search(pat, text, re.I), pat


def test_gen_review_fails_closed_on_short_row_and_unknown_level(tmp_path: Path) -> None:
    gen = _gen()
    m, out = tmp_path / "m.md", tmp_path / "o.md"
    m.write_text(MAP + "| C | short | `z` | E2 |\n", encoding="utf-8")
    assert gen.main(["--map", str(m), "--out", str(out)]) == 1
    m.write_text(MAP.replace("E3", "E2/E3"), encoding="utf-8")
    assert gen.main(["--map", str(m), "--out", str(out)]) == 1
    assert not out.exists()


def test_committed_review_structure() -> None:
    text = _text("REVIEW.md")
    assert text.startswith("# How to review this")
    assert "| Claim | Artifact | Level | Status | Known limit | Ticket |" in text
    rows = [ln for ln in text.splitlines() if ln.startswith("| ") and "---" not in ln][1:]
    assert rows
    for ln in rows:
        cells = [c.strip() for c in ln.strip("|").split("|")]
        assert len(cells) == 6, ln
        assert cells[2] in {"E1", "E2", "E3"}, ln
        if cells[2] == "E1":
            assert cells[3] == "designed, not built", ln
        else:
            assert cells[3] in {"built", "verified"}, ln
