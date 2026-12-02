"""Readiness probe: bounded, cached, and silent about internals (docs/api-contract.md).

Only Postgres decides readiness. Redis and `dbadmin` outages are degraded modes the API survives
(cache miss, in-process limits, admin writes answer 503), so they are reported in metrics and the
log but never pull the API out of rotation. Checks run concurrently under one timeout, and one
result is reused for `ttl_s`, so probing cannot open a connection per request.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import structlog

from rag_platform.metrics import READINESS_CHECKS

log = structlog.get_logger(__name__)
Check = Callable[[], Awaitable[None]]  # returns when healthy, raises otherwise
NAMES = ("postgres", "redis", "dbadmin")


@dataclass(frozen=True)
class ReadinessResult:
    checks: dict[str, str]  # name -> "ok" | "fail"

    @property
    def ready(self) -> bool:
        # `embedder` is present only when the real models are configured: fail closed without them
        return self.checks["postgres"] == "ok" and self.checks.get("embedder", "ok") == "ok"


class Readiness:
    def __init__(
        self,
        checks: dict[str, Check],
        *,
        timeout_s: float = 0.8,
        ttl_s: float = 2.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._checks = checks
        self._timeout = timeout_s
        self._ttl = ttl_s
        self._clock = clock
        self._lock = asyncio.Lock()
        self._cached: tuple[float, ReadinessResult] | None = None

    def _fresh(self) -> ReadinessResult | None:
        c = self._cached
        return c[1] if c and self._clock() - c[0] < self._ttl else None

    async def _one(self, name: str, check: Check) -> str:
        # One immediate retry: the first probe after a start (cold connection or client, loaded
        # host) can miss the timeout once; a genuinely down dependency fails both attempts.
        err = ""
        for _ in range(2):
            try:
                await asyncio.wait_for(check(), self._timeout)
            except Exception as e:  # noqa: BLE001 - any failure is just "fail"; class is logged
                err = type(e).__name__
                continue
            READINESS_CHECKS.labels(name, "ok").inc()
            return "ok"
        log.warning("readiness_check_failed", dependency=name, error=err)
        READINESS_CHECKS.labels(name, "fail").inc()
        return "fail"

    async def check(self) -> ReadinessResult:
        if (hit := self._fresh()) is not None:
            return hit
        async with self._lock:  # concurrent probes wait for one real check, then reuse it
            if (hit := self._fresh()) is not None:
                return hit
            names = list(self._checks)
            outs = await asyncio.gather(*(self._one(n, self._checks[n]) for n in names))
            result = ReadinessResult(dict(zip(names, outs, strict=True)))
            self._cached = (self._clock(), result)
            return result
