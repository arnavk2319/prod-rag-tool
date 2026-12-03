"""F-67: the privileged-ops service (dbadmin) is stopped, slow or Redis is down (ADR-0010).

Commit, audit verify and staging depend on dbadmin, so its failure must surface as a clean
503 (before any work, with Retry-After) or 504 (no reply in time), and must change nothing.
"""

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from rag_platform.adapters.redis_privileged_rpc import ALIVE_KEY, PrivilegedClient
from rag_platform.api.admin_deps import get_privileged_client
from tests.api import test_admin as _admin
from tests.auth_helpers import bearer
from tests.privileged_fakes import FakeRedis

KEY = "k" * 32
app = _admin.app  # re-exported fixtures: the admin API app with a fake session
client = _admin.client
env = _admin.env


def _wire(app: FastAPI, r: FakeRedis) -> None:
    app.dependency_overrides[get_privileged_client] = lambda: PrivilegedClient(
        r,  # type: ignore[arg-type]
        KEY,
        timeout_s=1,
    )


async def _verify(client: httpx.AsyncClient) -> httpx.Response:
    return await client.post("/v1/admin/audit:verify", headers=bearer("admin"))


async def test_dbadmin_stopped_is_503_with_retry_after_and_nothing_is_enqueued(
    app: FastAPI,
    client: httpx.AsyncClient,
    env: dict[str, Any],
) -> None:
    r = FakeRedis()  # no heartbeat key: the service is not running
    _wire(app, r)
    resp = await _verify(client)
    assert resp.status_code == 503 and resp.headers["retry-after"] == "5"
    assert resp.json()["error"]["code"] == "dependency_unavailable"
    assert r.stream == []


async def test_dbadmin_slow_is_504_dependency_unavailable(
    app: FastAPI,
    client: httpx.AsyncClient,
    env: dict[str, Any],
) -> None:
    r = FakeRedis()
    r.kv[ALIVE_KEY] = "1"  # alive, but never answers
    _wire(app, r)
    resp = await _verify(client)
    assert resp.status_code == 504
    assert resp.json()["error"]["code"] == "dependency_unavailable"
    assert len(r.stream) == 1


async def test_redis_down_is_503_with_retry_after(
    app: FastAPI,
    client: httpx.AsyncClient,
    env: dict[str, Any],
) -> None:
    r = FakeRedis()
    r.down = True
    _wire(app, r)
    resp = await _verify(client)
    assert resp.status_code == 503 and resp.headers["retry-after"] == "5"


async def test_commit_during_dbadmin_outage_leaves_the_alias_untouched() -> None:
    """A gate RPC failure happens before the swap: nothing changes, a retry is safe."""
    from rag_platform.adapters.rpc_index_version_store import RpcIndexVersionStore
    from rag_platform.domain.errors import UpstreamUnavailable

    swapped: list[str] = []

    class Inner:
        async def measure_tenants(self, *a: Any, **k: Any) -> Any:
            from rag_platform.services.index_versions import GateMeasures

            return GateMeasures()

        async def set_alias(self, *a: Any) -> None:
            swapped.append("swap")

    rpc = PrivilegedClient(FakeRedis(), KEY, timeout_s=1)  # type: ignore[arg-type]
    store = RpcIndexVersionStore(Inner(), rpc)  # type: ignore[arg-type]
    with pytest.raises(UpstreamUnavailable):
        await store.measure("iv-1", ["a"], dim=384, sample=10)
    assert swapped == []
    await asyncio.sleep(0)


async def test_redis_restart_mid_queue_dbadmin_recovers_without_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R5b-5: after a Redis restart (stream, group, heartbeat gone) the same dbadmin process
    recreates its group, logs error types only, and completes a job; it never needs a restart."""
    from rag_platform.adapters import redis_privileged_rpc as rpc
    from rag_platform.domain import privileged_ops as po

    monkeypatch.setattr(rpc, "BEAT_EVERY_S", 0.01)
    r = FakeRedis()

    async def verify(_req: Any) -> dict[str, Any]:
        return {"ok": True}

    srv = rpc.PrivilegedServer(r, KEY, {po.OP_VERIFY: verify})  # type: ignore[arg-type]
    stop = asyncio.Event()
    task = asyncio.create_task(srv.run(stop))
    try:
        await asyncio.sleep(0.05)
        assert r.group and ALIVE_KEY in r.kv
        r.restart()  # Redis restarted: dbadmin keeps running
        await asyncio.sleep(0.05)
        assert srv.failing
        r.kv.pop(ALIVE_KEY, None)  # a beat may have landed before the failure was seen
        await asyncio.sleep(0.05)
        assert ALIVE_KEY not in r.kv  # stuck: no beats, so health reads dbadmin as not ok
        await _until(lambda: not srv.failing)  # one bounded backoff step, no fixed sleep
        await _until(lambda: ALIVE_KEY in r.kv)
        assert r.group
        r.blpop_wait_s = 5
        client = PrivilegedClient(r, KEY, timeout_s=2)  # type: ignore[arg-type]
        assert await client.call(po.OP_VERIFY) == {"ok": True}
    finally:
        stop.set()
        task.cancel()


async def _until(cond: Callable[[], bool], timeout_s: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while not cond():
        assert asyncio.get_running_loop().time() < deadline, "condition not reached in time"
        await asyncio.sleep(0.01)


async def test_job_enqueued_while_stuck_is_served_once_the_group_is_recreated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller XADDs after the restart but before the group exists: the group is recreated at
    id 0, so that job is still delivered and answered exactly once."""
    from rag_platform.adapters import redis_privileged_rpc as rpc
    from rag_platform.domain import privileged_ops as po

    monkeypatch.setattr(rpc, "BEAT_EVERY_S", 0.01)
    r = FakeRedis()
    r.blpop_wait_s = 5
    served: list[str] = []

    async def verify(req: Any) -> dict[str, Any]:
        served.append(req.job_id)
        return {"ok": True}

    srv = rpc.PrivilegedServer(r, KEY, {po.OP_VERIFY: verify})  # type: ignore[arg-type]
    stop = asyncio.Event()
    task = asyncio.create_task(srv.run(stop))
    try:
        await _until(lambda: r.group)
        r.restart()
        await _until(lambda: srv.failing)
        r.kv[ALIVE_KEY] = "1"  # the caller saw a heartbeat just before it expired
        client = PrivilegedClient(r, KEY, timeout_s=5)  # type: ignore[arg-type]
        call = asyncio.create_task(client.call(po.OP_VERIFY))
        await _until(lambda: len(r.stream) == 1)
        assert srv.failing and not r.group  # enqueued while stuck, before the group exists
        assert await call == {"ok": True}
        assert len(served) == 1 and r.group
    finally:
        stop.set()
        task.cancel()
