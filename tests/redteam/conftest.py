"""Red-team suite: every test here carries the `redteam` marker; shared helpers on the path."""

import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parents[1]
for _p in (str(_TESTS / "integration"), str(_TESTS.parent), str(Path(__file__).parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    here = str(Path(__file__).parent)
    for item in items:
        if str(item.path).startswith(here):
            item.add_marker(pytest.mark.redteam)
