"""docs/failure-matrix.md stays honest: every row names a test that exists."""

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location(
    "check_failure_matrix", ROOT / "scripts/check_failure_matrix.py"
)
assert _spec and _spec.loader
check = importlib.util.module_from_spec(_spec)
sys.modules["check_failure_matrix"] = check
_spec.loader.exec_module(check)


def test_every_matrix_row_names_an_existing_test() -> None:
    assert check.problems() == []


def test_checker_flags_a_row_without_a_test_id_and_a_missing_function(tmp_path: Path) -> None:
    m = tmp_path / "m.md"
    m.write_text(
        "| F-01 | a | b | c | none |\n"
        "| F-02 | a | b | c | `tests/chaos/test_llm_faults.py::test_nope` |\n"
        "| F-03 | a | b | c | `tests/chaos/test_llm_faults.py::"
        "test_provider_timeout_falls_through_to_next_model` |\n"
    )
    bad = check.problems(m, ROOT)
    assert len(bad) == 2 and "F-01" in bad[0] and "F-02" in bad[1]


def test_every_chaos_test_is_in_the_matrix_or_is_the_checker() -> None:
    """New chaos tests must be added to the matrix (the checker's own tests excepted)."""
    text = (ROOT / "docs/failure-matrix.md").read_text()
    missing = [
        f"{p.name}::{n}"
        for p in sorted((ROOT / "tests/chaos").glob("test_*.py"))
        if p.name != "test_failure_matrix.py"
        for n in sorted(check.defined_tests(p))
        if f"{p.name}::{n}`" not in text
    ]
    assert missing == []
