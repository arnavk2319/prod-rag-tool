"""Chaos suite wiring: every test here is marked `chaos`; integration helpers are importable.

Faults are injected in-process (scripted providers, dead or slow KV, failing writers, a killed
worker). Nothing opens a network socket unless a test is also marked `integration` (throwaway
Postgres via TEST_DATABASE_URL), and no paid API is ever called.
"""

import sys
from pathlib import Path

import pytest
from prometheus_client import REGISTRY

_TESTS = Path(__file__).resolve().parents[1]
for _p in (str(_TESTS / "integration"), str(_TESTS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_policy_tables import dsn  # noqa: E402,F401  (re-exported fixture: migrated throwaway DB)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if "tests/chaos" in str(item.fspath):
            item.add_marker(pytest.mark.chaos)


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


class Delta:
    """Counter delta since construction (the registry is process-global)."""

    def __init__(self, name: str, **labels: str) -> None:
        self.name, self.labels, self.start = name, labels, sample(name, **labels)

    @property
    def value(self) -> float:
        return sample(self.name, **self.labels) - self.start
