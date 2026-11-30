"""Make the integration helpers (retrieval_helpers.py) and the `evals` package importable."""

import sys
from pathlib import Path

_TESTS = Path(__file__).resolve().parents[1]
for _p in (str(_TESTS / "integration"), str(_TESTS.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)
