"""Key-value state for the cache, rate limits, token cap and idempotency (portable parts).

`MemoryKV` behaves like the shared store inside one process: it backs unit tests and is the
degraded-mode fallback when Redis is unreachable. `ResilientKV` pairs a primary store (Redis, see
`adapters/kv.py`) with it: a failed primary call marks the primary down for `cooldown_s` (so a
dead Redis costs one short timeout, not one per request) and callers choose per feature what
degraded mode means. Nothing here raises because the primary is down.
"""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

import structlog

from rag_platform.metrics import REDIS_UNAVAILABLE

log = structlog.get_logger()
T = TypeVar("T")


class KV(Protocol):
    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, ex: int, *, nx: bool = False) -> bool: ...
    async def delete(self, key: str) -> None: ...
    async def incrby(self, key: str, n: int, ex: int) -> int: ...
    async def take(self, key: str, capacity: int, per_minute: int) -> tuple[bool, int]:
        """Take one token from a bucket of `capacity` refilled at `per_minute`."""
        ...


class MemoryKV:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._data: dict[str, tuple[str, float]] = {}
        self._buckets: dict[str, tuple[float, float]] = {}

    def _live(self, key: str) -> str | None:
        item = self._data.get(key)
        if item is None:
            return None
        if item[1] <= self._clock():
            del self._data[key]
            return None
        return item[0]

    async def get(self, key: str) -> str | None:
        return self._live(key)

    async def set(self, key: str, value: str, ex: int, *, nx: bool = False) -> bool:
        if nx and self._live(key) is not None:
            return False
        self._data[key] = (value, self._clock() + ex)
        return True

    async def delete(self, key: str) -> None:
        self._data.pop(key, None)

    async def incrby(self, key: str, n: int, ex: int) -> int:
        cur = self._live(key)
        if cur is None:
            self._data[key] = (str(n), self._clock() + ex)
            return n
        total = int(cur) + n
        self._data[key] = (str(total), self._data[key][1])
        return total

    async def take(self, key: str, capacity: int, per_minute: int) -> tuple[bool, int]:
        now, rate = self._clock(), per_minute / 60
        tokens, ts = self._buckets.get(key, (float(capacity), now))
        tokens = min(float(capacity), tokens + max(0.0, now - ts) * rate)
        if tokens >= 1:
            self._buckets[key] = (tokens - 1, now)
            return True, 0
        self._buckets[key] = (tokens, now)
        return False, max(1, math.ceil((1 - tokens) / rate))


class ResilientKV:
    """Redis when it answers, otherwise the caller's chosen degraded behaviour."""

    def __init__(
        self,
        primary: KV | None,
        *,
        cooldown_s: float = 15.0,
        call_timeout_s: float = 0.4,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._primary = primary
        self._cooldown = cooldown_s
        self._call_timeout = call_timeout_s
        self._clock = clock
        self._down_until = 0.0
        self.local = MemoryKV(clock)  # per-process state used while Redis is down

    @property
    def degraded(self) -> bool:
        return self._primary is None or self._clock() < self._down_until

    async def try_primary(self, op: Callable[[KV], Awaitable[T]]) -> tuple[bool, Any]:
        """(True, result) from Redis, or (False, None) when it is down or just failed."""
        if self._primary is None or self._clock() < self._down_until:
            return False, None
        try:
            # A hung call is an outage like an unreachable one: abandoned after the timeout.
            return True, await asyncio.wait_for(op(self._primary), self._call_timeout)
        except Exception as e:  # noqa: BLE001 - Redis trouble must never become a 500
            REDIS_UNAVAILABLE.labels(error=type(e).__name__).inc()
            self._down_until = self._clock() + self._cooldown
            log.warning("redis_unavailable", error=type(e).__name__, cooldown_s=self._cooldown)
            return False, None
