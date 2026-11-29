"""docs/threat-model.md stays honest: every row names tests that exist."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import check_threat_model as ctm  # noqa: E402


def test_every_threat_row_names_an_existing_test() -> None:
    assert ctm.check() == []


def test_the_check_fails_on_a_missing_test_and_a_missing_file(tmp_path: Path) -> None:
    doc = tmp_path / "tm.md"
    doc.write_text(
        "| T-1 | a | b | `tests/redteam/test_oversized.py::test_nope` | unit |\n"
        "| T-2 | a | b | `tests/redteam/nope.py::test_x` | unit |\n"
        "| T-3 | a | b | no id here | unit |\n"
        "| T-4 | a | b | `tests/redteam/test_oversized.py::test_boundary_length_is_accepted` |\n"
    )
    out = ctm.check(doc, ROOT)
    assert len(out) == 3 and not any("T-4" in p for p in out)
