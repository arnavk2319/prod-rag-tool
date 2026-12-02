"""Worker liveness heartbeat in Redis: worker id and a unix timestamp, nothing else (no PII).

The worker writes one key with a TTL, so a dead worker's key expires and reads as down. A write
failure is logged and swallowed: the heartbeat must never stop the worker.
"""

import asyncio
import contextlib
import json
import time
from collections.abc import Callable
from typing import Any

import structlog
from redis.asyncio import Redis

_log = structlog.get_logger(__name__)
HEARTBEAT_KEY = "rag:worker:heartbeat"
_SOCKET_TIMEOUT_S = 2.0
TTL_FACTOR = 4  # key outlives the stale threshold, so stale is observable before down


def ttl_for(stale_after_s: int) -> int:
    return max(1, stale_after_s * TTL_FACTOR)


class HeartbeatWriter:
    """`beat()` is called every loop cycle; it writes at most once per `interval_s`."""

    def __init__(
        self,
        client: Any,
        worker_id: str,
        *,
        interval_s: float,
        ttl_s: int,
        clock: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        self._r = client
        self._id = worker_id
        self._interval = interval_s
        self._ttl = ttl_s
        self._clock = clock
        self._mono = mono
        self._last: float | None = None

    @classmethod
    def from_url(
        cls, url: str, worker_id: str, *, interval_s: float, ttl_s: int
    ) -> "HeartbeatWriter":
        client = Redis.from_url(url, decode_responses=True, socket_timeout=_SOCKET_TIMEOUT_S)
        return cls(client, worker_id, interval_s=interval_s, ttl_s=ttl_s)

    async def beat(self) -> bool:
        now = self._mono()
        if self._last is not None and now - self._last < self._interval:
            return False
        self._last = now  # throttle failures too, so a dead store is not hammered
        try:
            payload = json.dumps({"worker_id": self._id, "ts": self._clock()})
            await self._r.set(HEARTBEAT_KEY, payload, ex=self._ttl)
        except Exception as e:  # noqa: BLE001 - never crash the worker over a heartbeat
            _log.warning("worker_heartbeat_failed", error_type=type(e).__name__)
            return False
        return True

    async def run(self, stop: asyncio.Event) -> None:
        """Beat every `interval_s` on the worker's own event loop until `stop` is set.

        Runs as a task beside the job loop, so a long job keeps the worker reading as alive. It
        shares the loop with the job: a blocked loop or a dead process stops the beats, and the
        key expires. Trade-off: a job hung on an `await` (loop still turning) keeps beating.
        """
        while not stop.is_set():
            await self.beat()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=self._interval)

    async def aclose(self) -> None:
        try:
            await self._r.aclose()
        except Exception as e:  # noqa: BLE001 - shutdown must finish
            _log.warning("worker_heartbeat_close_failed", error_type=type(e).__name__)


async def read_heartbeat(client: Any, *, now: float) -> float | None:
    """Age in seconds of the last heartbeat, None when absent or unreadable."""
    raw = await client.get(HEARTBEAT_KEY)
    if not raw:
        return None
    try:
        ts = float(json.loads(raw)["ts"])
    except (ValueError, KeyError, TypeError):
        return None
    return max(0.0, now - ts)
