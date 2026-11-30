"""Check that public claims match committed artifacts.

Run: `uv run python -m tools.claims_check [--root DIR] [--private DIR]`.
Exit 0 = clean, 1 = findings.

Public rules (always run, need only the git checkout):
  numbers      a metric-like number in README.md (%, ms, s, tokens, USD, p50/p95) must sit on a line
               that links a committed report which contains that number plus hardware, a date and
               a dataset or corpus
  overclaims   banned phrases ("production-ready", "scales to", ...) in README.md and docs/ unless
               the same sentence states a limit (not, no, never, limit, only, simulated, ...)
  placeholders TODO, TBD, lorem ipsum or `<...>` style fill-ins in README.md and docs/
  private-refs `git grep` finds no tracked or untracked file that names a planning or agent-config
               path. Allowed to name them: three named tests that assert absence, the ignore
               files, the checker and its test, and scripts/.github/.githooks.

Private rules (read from --private, default `<root>/.planning`; skipped with a message when the
folder or file is absent, for example in CI, and enforced whenever it is present):
  evidence map  rows marked built or verified must name artifacts that exist (paths, `path::test`,
                `test_name`); rows at level E1 only must say "designed, not built"
  tickets       tickets marked `status: done` contain no placeholder text
"""

import argparse
import re
import subprocess  # noqa: S404
import sys
from pathlib import Path

OVERCLAIMS = (
    "production-ready",
    "production ready",
    "scales to",
    "enterprise-grade",
    "battle-tested",
    "infinitely scalable",
    "blazing fast",
    "bulletproof",
    "100% secure",
    "zero downtime",
)
# A claim is exempt only when an explicit negation sits right before it ("is not", "not yet",
# "does not claim to be", "never") or the sentence opens with a limits label.
NEGATED = re.compile(
    r"\b(?:not|never|isn't|aren't|nor|no claim)\b"
    r"(?:\s+(?:yet|claim|claims|to|be|is|a|an|the))*\s*$",
    re.I,
)
LIMITS_LABEL = re.compile(r"^\W*(?:known )?limits?\b\s*:", re.I)
PLACEHOLDER = re.compile(
    r"\bTODO\b|\bTBD\b|\blorem\b|<\.\.\.>"
    r"|<(?:your|insert|fill|todo|tbd|placeholder)[^>\n]*>",
    re.I,
)
_NUM = r"\d+(?:[.,]\d+)?"
_UNIT = (
    r"(?:%|ms\b|seconds?\b|secs?\b|s\b|minutes?\b|mins?\b|hours?\b|tokens?\b|USD\b|req/s\b|x\b|×)"
)
METRIC_NUM = re.compile(
    rf"(?<![\w.,$]){_NUM}\s?{_UNIT}"  # 95%, 12 ms, 1.2 seconds, 3x
    rf"|\${_NUM}"  # $0.01
    r"|\bp(?:50|95|99)\b"  # p95
    r"|(?<![\w.,])\d+[.,]\d+(?![\w.,%])"  # bare decimal like 0.91
)
HW = re.compile(r"hardware|\bcpu\b|machine|laptop|apple|\bgpu\b", re.I)
DATE = re.compile(r"\b20\d\d-\d\d-\d\d\b")
DATASET = re.compile(r"dataset|corpus|golden", re.I)
LINK = re.compile(r"\]\(([^)#\s]+)")
PRIVATE_GREP = r"\.planning/|\.claude/|CLAUDE\.md"
PRIVATE_EXCLUDE = (
    ":!scripts",
    ":!.github",
    ":!.githooks",
    ":!tests/unit/test_ops_scripts.py",
    ":!tests/unit/test_readme.py",
    ":!tests/unit/test_status_doc.py",
    ":!tests/unit/test_claims_check.py",
    ":!.dockerignore",
    ":!.gitignore",
    ":!tools/claims_check.py",
)
ARTIFACT_EXT = (".py", ".json", ".md", ".yaml", ".yml", ".sql", ".sh", ".toml", ".ts")


def _public_docs(root: Path) -> list[Path]:
    files = [root / "README.md"] + sorted((root / "docs").rglob("*.md"))
    return [f for f in files if f.is_file()]


def _rel(p: Path, root: Path) -> str:
    return str(p.relative_to(root))


def _prose_lines(text: str) -> list[tuple[int, str]]:
    """(line number, line) outside fenced code blocks."""
    out, fenced = [], False
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
        elif not fenced:
            out.append((n, line))
    return out


def check_placeholders(paths: list[Path], root: Path) -> list[str]:
    errs = []
    for p in paths:
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            m = PLACEHOLDER.search(line)
            if m:
                errs.append(f"placeholder text {m.group(0)!r} in {_rel(p, root)}:{n}")
    return errs


def _claim_is_limited(sentence: str, start: int) -> bool:
    return bool(LIMITS_LABEL.search(sentence) or NEGATED.search(sentence[:start]))


def check_overclaims(paths: list[Path], root: Path) -> list[str]:
    """Scan whole files (code fences included); hyphen-wrapped and wrapped lines are joined."""
    errs = []
    for p in paths:
        text = re.sub(r"-\n\s*", "-", p.read_text(encoding="utf-8"))
        text = re.sub(r"\s+", " ", text)
        for sentence in re.split(r"(?<=[.!?;])\s+", text):
            low = sentence.lower()
            for w in OVERCLAIMS:
                i = low.find(w)
                if i >= 0 and not _claim_is_limited(sentence, i):
                    where = f"{_rel(p, root)}: {sentence[:70]!r}"
                    errs.append(f"overclaim {w!r} without a stated limit in {where}")
    return errs


def _number_in_report(token: str, text: str) -> bool:
    """Token-aware lookup: boundaries on the number and the same unit or format."""
    if re.fullmatch(r"p(?:50|95|99)", token):
        return bool(re.search(rf"\b{token}\b", text))
    m = re.fullmatch(rf"(\$?)({_NUM})(?:(\s?)(.+))?", token)
    if not m:
        return token in text
    dollar, num, _, unit = m.groups()
    pat = r"(?<![\d.,])" + re.escape(dollar) + re.sub(r"\\?[.,]", "[.,]", re.escape(num))
    if unit:
        pat += r"\s?" + re.escape(unit) + (r"(?!\w)" if unit[-1].isalnum() else "")
    else:
        pat += r"(?![\d]|[.,]\d)"
    return bool(re.search(pat, text))


def check_readme_numbers(root: Path) -> list[str]:
    readme = root / "README.md"
    if not readme.is_file():
        return []
    errs = []
    for n, line in _prose_lines(readme.read_text(encoding="utf-8")):
        nums = [m.group(0) for m in METRIC_NUM.finditer(line)]
        if not nums:
            continue
        targets = [t for t in LINK.findall(line) if not t.startswith(("http", "mailto"))]
        reports = [root / t for t in targets if (root / t).is_file()]
        if not reports:
            errs.append(
                f"README.md:{n}: metric number {nums[0]!r} has no link to a committed report"
            )
            continue
        text = "\n".join(r.read_text(encoding="utf-8", errors="replace") for r in reports)
        for num in nums:
            if not _number_in_report(num, text):
                errs.append(f"README.md:{n}: {num!r} not found in linked report")
        for label, rx in (("hardware", HW), ("date", DATE), ("dataset", DATASET)):
            if not rx.search(text):
                errs.append(f"README.md:{n}: linked report names no {label}")
    return errs


def check_private_refs(root: Path) -> list[str]:
    proc = subprocess.run(  # noqa: S603
        ["git", "grep", "-nE", "--untracked", PRIVATE_GREP, "--", ".", *PRIVATE_EXCLUDE],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        cwd=root,
    )
    if proc.returncode not in (0, 1):
        return [f"git grep failed: {proc.stderr.strip()}"]
    return [f"private path referenced: {ln}" for ln in proc.stdout.splitlines()]


def _table_rows(text: str) -> list[list[str]]:
    rows = []
    for line in text.splitlines():
        if line.startswith("|") and not re.match(r"^\|[\s:-]+\|", line):
            rows.append([c.strip() for c in line.strip().strip("|").split("|")])
    return rows[1:] if rows else []  # drop header


def _test_exists(root: Path, path: Path | None, name: str) -> bool:
    files = [path] if path else sorted((root / "tests").rglob("*.py"))
    return any(f.is_file() and f"def {name}" in f.read_text(encoding="utf-8") for f in files)


def check_evidence_map(text: str, root: Path) -> list[str]:
    errs = []
    for cells in _table_rows(text):
        if len(cells) < 6:
            continue
        claim, proof, level, status = cells[1], cells[2], cells[3], cells[4]
        limit = cells[5] if len(cells) > 5 else ""
        levels = {x.strip() for x in level.split("/")}
        if levels == {"E1"} and "designed, not built" not in (claim + " " + limit).lower():
            errs.append(f"evidence map {claim!r}: E1 item not labelled 'designed, not built'")
        if status.lower() not in ("built", "verified"):
            continue
        tokens = re.findall(r"`([^`]+)`", proof)
        if not tokens:
            errs.append(f"evidence map {claim!r}: built row names no artifact")
        for tok in tokens:
            path_part, _, test_id = tok.partition("::")
            if "/" in path_part or path_part.endswith(ARTIFACT_EXT):
                matches = list(root.glob(path_part))
                if not matches:
                    errs.append(f"evidence map {claim!r}: missing artifact {path_part}")
                elif test_id and not _test_exists(root, matches[0], test_id):
                    errs.append(f"evidence map {claim!r}: missing test {tok}")
            elif re.fullmatch(r"test_\w+", tok) and not _test_exists(root, None, tok):
                errs.append(f"evidence map {claim!r}: missing test {tok}")
    return errs


def check_done_tickets(tickets: Path, root: Path) -> list[str]:
    errs = []
    for t in sorted(tickets.glob("*.md")):
        body = t.read_text(encoding="utf-8")
        if re.search(r"^status:\s*done\b", body, re.M):
            for n, line in enumerate(body.splitlines(), 1):
                m = PLACEHOLDER.search(line)
                if m:
                    errs.append(f"placeholder text {m.group(0)!r} in done ticket {t.name}:{n}")
    return errs


def run(root: Path, private: Path) -> tuple[list[str], list[str]]:
    """Return (errors, notes)."""
    docs = _public_docs(root)
    errs = (
        check_readme_numbers(root)
        + check_overclaims(docs, root)
        + check_placeholders(docs, root)
        + check_private_refs(root)
    )
    notes = []
    emap = private / "evidence-map.md"
    if emap.is_file():
        errs += check_evidence_map(emap.read_text(encoding="utf-8"), root)
    else:
        notes.append(f"skipped evidence-map rules: {emap} not present")
    tickets = private / "tickets"
    if tickets.is_dir():
        errs += check_done_tickets(tickets, root)
    else:
        notes.append(f"skipped done-ticket rule: {tickets} not present")
    return errs, notes


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="tools.claims_check")
    ap.add_argument("--root", default=".", help="repository root (default: cwd)")
    ap.add_argument(
        "--private", default=None, help="optional private folder (default: <root>/.planning)"
    )
    args = ap.parse_args(argv)
    root = Path(args.root).resolve()
    private = Path(args.private).resolve() if args.private else root / ".planning"
    if args.private and not private.is_dir():
        print(f"FAIL claims: --private path {private} does not exist", file=sys.stderr)
        return 2
    errs, notes = run(root, private)
    for n in notes:
        print(f"note: {n}", file=sys.stderr)
    for e in errs:
        print(f"FAIL claims: {e}", file=sys.stderr)
    return 1 if errs else 0


if __name__ == "__main__":
    raise SystemExit(main())
