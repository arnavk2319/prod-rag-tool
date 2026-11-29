"""Fail when a row of docs/failure-matrix.md names no existing test.

A test id is `tests/chaos/<file>.py::<function>`; the function must be defined in that file.
Usage: python scripts/check_failure_matrix.py  (exit 1 and a list of bad rows on failure).
"""

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MATRIX = ROOT / "docs" / "failure-matrix.md"
ROW = re.compile(r"^\|\s*(F-\d+)\s*\|(.*)\|\s*$")
TEST_ID = re.compile(r"`(tests/chaos/[\w]+\.py)::(\w+)(?:\[[^`]*\])?`")


def defined_tests(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return {
        n.name
        for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name.startswith("test_")
    }


def problems(matrix: Path = MATRIX, root: Path = ROOT) -> list[str]:
    bad: list[str] = []
    rows = 0
    for line in matrix.read_text(encoding="utf-8").splitlines():
        m = ROW.match(line)
        if not m:
            continue
        rows += 1
        found = TEST_ID.findall(line)
        if not found:
            bad.append(f"{m.group(1)}: no test id")
            continue
        for rel, name in found:
            f = root / rel
            if not f.is_file() or name not in defined_tests(f):
                bad.append(f"{m.group(1)}: {rel}::{name} does not exist")
    if rows == 0:
        bad.append("no rows found")
    return bad


def main() -> int:
    bad = problems()
    for b in bad:
        print(b, file=sys.stderr)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
