"""Pure helpers for robust latency measurement (T-052): warmup, N, percentiles, host load.

No database or app imports, so they are unit-testable with a fake clock.
"""

import math
import os
from collections.abc import Awaitable, Callable

HIT_WARMUP = 30  # discarded iterations before the cache-hit sample
HIT_ITERATIONS = 200  # documented minimum N for the cache-hit row
LOAD_WARN_PER_CPU = 0.7  # 1-min load average per CPU above which the run is flagged as noisy


def percentile(xs: list[float], q: float) -> float:
    s = sorted(xs)
    return s[max(math.ceil(q * len(s)) - 1, 0)] if s else float("nan")


async def sample(
    fn: Callable[[], Awaitable[None]],
    clock: Callable[[], float],
    warmup: int = HIT_WARMUP,
    n: int = HIT_ITERATIONS,
) -> list[float]:
    """Run `fn` `warmup` times (discarded) then `n` times; return per-call milliseconds."""
    for _ in range(warmup):
        await fn()
    out: list[float] = []
    for _ in range(n):
        t = clock()
        await fn()
        out.append((clock() - t) * 1000)
    return out


def host_load() -> dict[str, float | int | None]:
    cpus = os.cpu_count() or 1
    try:
        l1 = os.getloadavg()[0]
    except (OSError, AttributeError):
        return {"cpus": cpus, "load1": None, "load_per_cpu": None}
    return {"cpus": cpus, "load1": round(l1, 2), "load_per_cpu": round(l1 / cpus, 2)}


def load_warning(load: dict[str, float | int | None]) -> str | None:
    per = load.get("load_per_cpu")
    if per is None or per <= LOAD_WARN_PER_CPU:
        return None
    return (
        f"WARNING: host load {load['load1']} on {load['cpus']} cpus ({per}/cpu > "
        f"{LOAD_WARN_PER_CPU}); latency rows are noisy, re-run on an idle host"
    )
