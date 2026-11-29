"""Reads the machine-readable perf thresholds from docs/slo.md (the single source of truth)."""

import os
import re
from pathlib import Path

SLO_PATH = Path(__file__).resolve().parents[1] / "docs" / "slo.md"
_BLOCK = re.compile(r"<!-- perf-thresholds\n(.*?)-->", re.DOTALL)
KEYS = ("miss_p95_ms", "hit_p95_ms", "retrieval_sql_p95_ms")


def thresholds(path: Path = SLO_PATH) -> dict[str, float]:
    m = _BLOCK.search(path.read_text(encoding="utf-8"))
    if not m:
        raise ValueError(f"{path.name}: no perf-thresholds block")
    out: dict[str, float] = {}
    for line in m.group(1).splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = float(v)
    missing = [k for k in KEYS if k not in out]
    if missing:
        raise ValueError(f"{path.name}: missing thresholds {missing}")
    return out


def gate(path: Path = SLO_PATH) -> dict[str, float]:
    """Thresholds the tests assert: the SLO targets times `PERF_TEST_MARGIN` (default 3).

    The margin keeps the tests stable on a shared laptop; `perf.run` and the measured table in
    docs/slo.md compare against the unscaled targets. Set `PERF_TEST_MARGIN=1` on idle hardware.
    """
    m = float(os.environ.get("PERF_TEST_MARGIN", "3"))
    return {k: v * m for k, v in thresholds(path).items()}
