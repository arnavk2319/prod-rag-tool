"""Fail if a docs/threat-model.md row names a test that does not exist.

A test id is `path/to/test_file.py::test_name` (a trailing `[param]` is ignored). Every table row
under "Attacker goals and mitigations" needs at least one id, and each id must resolve to a
`def test_name` in that file. Exit 0 when all rows resolve, 1 otherwise.
"""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "threat-model.md"
_ID = re.compile(r"`(tests/[\w/]+\.py)::(\w+)(?:\[[^`]*\])?`")


def check(doc: Path = DOC, root: Path = ROOT) -> list[str]:
    problems: list[str] = []
    rows = 0
    for n, line in enumerate(doc.read_text(encoding="utf-8").splitlines(), 1):
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not line.startswith("| T-") or len(cells) < 5:
            continue
        rows += 1
        ids = _ID.findall(line)
        if not ids:
            problems.append(f"line {n}: row {cells[0]} names no test id")
        for path, name in ids:
            f = root / path
            if not f.is_file():
                problems.append(f"line {n}: {path} does not exist")
            elif not re.search(rf"^\s*(?:async\s+)?def {name}\(", f.read_text("utf-8"), re.M):
                problems.append(f"line {n}: {path}::{name} not found")
    if rows == 0:
        problems.append("no threat rows found")
    return problems


def main() -> int:
    problems = check()
    for p in problems:
        print(p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
