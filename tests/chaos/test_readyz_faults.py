"""F-71..F-73: a dependency behind /readyz goes down (probe stays bounded, shape fixed)."""

import asyncio

import httpx
import psycopg
from redis.exceptions import RedisError

from rag_platform.adapters._pg import normalize_dsn
from rag_platform.adapters.redis_privileged_rpc import ALIVE_KEY
from rag_platform.api.app import create_app
from rag_platform.api.ready_deps import get_readiness
from rag_platform.services.readiness import Readiness
from tests.privileged_fakes import FakeRedis


def _client(r: FakeRedis, dead_dsn: str | None = None) -> httpx.AsyncClient:
    async def postgres() -> None:
        if dead_dsn:  # a real refused connection, not a stub
            async with await psycopg.AsyncConnection.connect(
                normalize_dsn(dead_dsn), connect_timeout=1
            ):
                pass

    async def redis_ping() -> None:
        if r.down:
            raise RedisError("redis down")

    async def dbadmin() -> None:
        if not await r.exists(ALIVE_KEY):
            raise LookupError("no heartbeat")

    app = create_app()
    ready = Readiness({"postgres": postgres, "redis": redis_ping, "dbadmin": dbadmin}, ttl_s=0)
    app.dependency_overrides[get_readiness] = lambda: ready
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_postgres_down_makes_readyz_503_without_leaking_the_dsn() -> None:
    r = FakeRedis()
    await r.set(ALIVE_KEY, "1")
    c = _client(r, "postgresql+psycopg://rag_svc:s3cret@127.0.0.1:1/rag")
    resp = await asyncio.wait_for(c.get("/readyz"), 3)
    assert resp.status_code == 503 and resp.headers["Retry-After"] == "5"
    assert resp.json()["checks"] == {"postgres": "fail", "redis": "ok", "dbadmin": "ok"}
    assert "s3cret" not in resp.text and "127.0.0.1" not in resp.text


async def test_redis_down_only_degrades_readiness() -> None:
    r = FakeRedis()
    await r.set(ALIVE_KEY, "1")
    r.down = True
    resp = await _client(r).get("/readyz")
    assert resp.status_code == 200 and resp.json() == {"status": "ready"}


async def test_dbadmin_heartbeat_missing_only_degrades_readiness() -> None:
    resp = await _client(FakeRedis()).get("/readyz")
    assert resp.status_code == 200 and resp.json() == {"status": "ready"}
