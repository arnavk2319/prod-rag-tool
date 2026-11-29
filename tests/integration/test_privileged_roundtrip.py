"""ADR-0010 round trip: API-side store -> Redis -> dbadmin handlers -> Postgres (real services).

Needs TEST_DATABASE_URL (superuser, stands in for the owner) and TEST_REDIS_URL; skipped without.
"""

import asyncio
import os
import uuid
from collections.abc import AsyncIterator

import pytest
from index_version_helpers import make_service
from ingest_helpers import make_stack, q
from redis.asyncio import Redis
from test_ingest_pipeline import _ingest, dsn  # noqa: F401  (fixture)

from rag_platform.adapters.redis_privileged_rpc import PrivilegedClient, PrivilegedServer
from rag_platform.adapters.rpc_index_version_store import RpcIndexVersionStore
from rag_platform.adapters.sql_index_versions import SqlIndexVersionStore
from rag_platform.domain import privileged_ops as po
from rag_platform.domain.errors import Conflict
from rag_platform.worker.privileged import OwnerOps

pytestmark = pytest.mark.integration
KEY = "k" * 32


@pytest.fixture
async def channel(dsn: str) -> AsyncIterator[PrivilegedClient]:  # noqa: F811
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not set")
    redis = Redis.from_url(url, decode_responses=True)
    try:
        await redis.ping()
    except Exception:  # noqa: BLE001
        pytest.skip("TEST_REDIS_URL unreachable")
    # a private stream per test would need a different constant; clean the shared keys instead
    await redis.delete("admin.jobs", "admin.dbadmin.alive")
    server = PrivilegedServer(redis, KEY, OwnerOps(dsn).handlers(), consumer=uuid.uuid4().hex)
    stop = asyncio.Event()
    task = asyncio.create_task(server.run(stop))
    await asyncio.sleep(0.3)  # first heartbeat
    yield PrivilegedClient(redis, KEY, timeout_s=10)
    stop.set()
    task.cancel()
    await redis.aclose()


async def test_commit_gate_partition_retain_and_verify_through_dbadmin(
    dsn: str,  # noqa: F811
    channel: PrivilegedClient,
) -> None:
    s = make_stack(dsn)
    v1 = await _ingest(s, "a.txt", "alpha")
    # staging is done on the app role; the gate's cross-tenant count goes over RPC
    svc = make_service(s)
    svc._store = RpcIndexVersionStore(SqlIndexVersionStore(dsn), channel)  # type: ignore[attr-defined]
    res = await svc.commit(v1)
    assert res.passed and q(dsn, "SELECT index_version FROM index_alias")[0][0] == v1

    assert (await channel.call(po.OP_VERIFY))["first_bad"] is None
    v2 = await _ingest(s, "b.txt", "bravo")
    await svc.commit(v2)
    out = await channel.call(po.OP_RETAIN, keep=1)  # idempotent and never drops live or its parent
    assert v2 not in out["removed"] and v1 not in out["removed"]
    assert (await channel.call(po.OP_RETAIN, keep=1))["removed"] == []

    with pytest.raises(Conflict):  # a committed version is not being staged
        await channel.call(po.OP_PARTITION, index_version=v2)
