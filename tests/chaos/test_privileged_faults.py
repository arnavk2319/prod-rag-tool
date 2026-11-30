"""F-67: the privileged-ops service (dbadmin) is stopped, slow or Redis is down (ADR-0010).

Commit, audit verify and staging depend on dbadmin, so its failure must surface as a clean
503 (before any work, with Retry-After) or 504 (no reply in time), and must change nothing.
"""

import asyncio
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
