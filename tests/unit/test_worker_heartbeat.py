"""T-060: worker heartbeat writer, the worker loop, and the health probe."""

import asyncio
import json
from typing import Any

import pytest

from rag_platform.services import system_health
from rag_platform.worker.heartbeat import HEARTBEAT_KEY, HeartbeatWriter, read_heartbeat, ttl_for
from rag_platform.worker.ingest_worker import IngestWorker


class FakeStore:
    def __init__(self, *, fail: bool = False) -> None:
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.fail = fail

    async def set(self, key: str, value: str, ex: int) -> None:
        if self.fail:
            raise ConnectionError("down")
        self.data[key] = value
        self.ttl[key] = ex

    async def get(self, key: str) -> str | None:
        if self.fail:
            raise ConnectionError("down")
        return self.data.get(key)

    async def aclose(self) -> None:
        return None


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def _writer(store: Any, clock: Clock, interval: float = 5.0) -> HeartbeatWriter:
    return HeartbeatWriter(
        store, "w1", interval_s=interval, ttl_s=ttl_for(30), clock=clock, mono=clock
    )


async def test_worker_heartbeat_payload_has_only_id_and_ts() -> None:
    store, clock = FakeStore(), Clock()
    assert await _writer(store, clock).beat()
    assert json.loads(store.data[HEARTBEAT_KEY]) == {"worker_id": "w1", "ts": 1000.0}
    assert store.ttl[HEARTBEAT_KEY] == 120


async def test_worker_heartbeat_is_throttled_to_interval() -> None:
    store, clock = FakeStore(), Clock()
    w = _writer(store, clock)
    assert await w.beat()
    clock.t += 1
    assert not await w.beat()
    clock.t += 5
    assert await w.beat()


async def test_worker_heartbeat_store_failure_never_raises() -> None:
    w = _writer(FakeStore(fail=True), Clock())
    assert await w.beat() is False


class StopAfter:
    """Idle queue that stops the worker after n claims."""

    def __init__(self, stop: asyncio.Event, n: int) -> None:
        self.stop, self.n, self.calls = stop, n, 0

    async def claim(self, consumer: str, *, block_ms: int = 0, min_idle_ms: int = 0) -> None:
        self.calls += 1
        if self.calls >= self.n:
            self.stop.set()

    async def ack(self, message_id: str) -> None:
        raise AssertionError


@pytest.mark.parametrize("fail", [False, True])
async def test_worker_heartbeat_idle_cycle_writes_and_failure_keeps_loop_alive(
    fail: bool,
) -> None:
    store = FakeStore(fail=fail)
    stop = asyncio.Event()
    q = StopAfter(stop, 3)
    w = IngestWorker(q, None, consumer="c", heartbeat=_writer(store, Clock()))  # type: ignore[arg-type]
    await asyncio.wait_for(w.run(stop), 2)
    assert q.calls == 3
    assert (HEARTBEAT_KEY in store.data) is (not fail)


def _patch_redis(monkeypatch: pytest.MonkeyPatch, store: FakeStore) -> None:
    from redis.asyncio import Redis

    monkeypatch.setattr(Redis, "from_url", classmethod(lambda cls, *a, **k: store))


async def _probe(monkeypatch: pytest.MonkeyPatch, store: FakeStore) -> tuple[str, str | None]:
    _patch_redis(monkeypatch, store)
    status, detail = await system_health.worker_probe("redis://x", 30)()
    return status.value, detail


async def test_worker_heartbeat_fresh_is_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    store = FakeStore()
    store.data[HEARTBEAT_KEY] = json.dumps({"worker_id": "w1", "ts": time.time() - 2})
    status, detail = await _probe(monkeypatch, store)
    assert status == "ok" and detail and "ago" in detail


async def test_worker_heartbeat_old_is_stale_down(monkeypatch: pytest.MonkeyPatch) -> None:
    import time

    store = FakeStore()
    store.data[HEARTBEAT_KEY] = json.dumps({"worker_id": "w1", "ts": time.time() - 90})
    status, detail = await _probe(monkeypatch, store)
    assert status == "down" and detail and detail.startswith("stale")


async def test_worker_heartbeat_missing_or_store_down_is_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert (await _probe(monkeypatch, FakeStore()))[0] == "down"
    assert (await _probe(monkeypatch, FakeStore(fail=True)))[0] == "down"


async def test_worker_heartbeat_garbage_value_reads_as_missing() -> None:
    store = FakeStore()
    store.data[HEARTBEAT_KEY] = "not json"
    assert await read_heartbeat(store, now=5.0) is None


async def test_beat_task_keeps_worker_ok_during_slow_job() -> None:
    store, clock = FakeStore(), Clock()
    w = _writer(store, clock, interval=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run(stop))
    await asyncio.sleep(0.05)  # job "running": loop turns, task beats
    clock.t += 100.0  # fake clock far past the stale threshold
    await asyncio.sleep(0.05)
    stop.set()
    await task
    age = await read_heartbeat(store, now=clock.t)
    assert age is not None and age < 1.0


async def test_dead_worker_goes_down_after_stale() -> None:
    store, clock = FakeStore(), Clock()
    w = _writer(store, clock, interval=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run(stop))
    await asyncio.sleep(0.05)
    task.cancel()  # process died / loop blocked: no more beats
    with pytest.raises(asyncio.CancelledError):
        await task
    clock.t += 31.0
    age = await read_heartbeat(store, now=clock.t)
    assert age is not None and age > 30


async def test_shutdown_closes_client() -> None:
    closed: list[bool] = []

    class Store(FakeStore):
        async def aclose(self) -> None:
            closed.append(True)

    w = _writer(Store(), Clock())
    await w.aclose()
    assert closed == [True]


async def test_store_failure_never_stops_run_or_close() -> None:
    class Bad(FakeStore):
        async def aclose(self) -> None:
            raise ConnectionError("x")

    store, clock = Bad(fail=True), Clock()
    w = _writer(store, clock, interval=0.01)
    stop = asyncio.Event()
    task = asyncio.create_task(w.run(stop))
    await asyncio.sleep(0.05)
    assert not task.done()
    stop.set()
    await task
    await w.aclose()
