"""Wiring for `/readyz` (overridable in tests): the three dependency checks."""

import psycopg
from fastapi import Request
from redis.asyncio import Redis

from rag_platform.adapters._pg import normalize_dsn
from rag_platform.adapters.embedders import resolve_embedding_backend, warm_up
from rag_platform.adapters.redis_privileged_rpc import ALIVE_KEY
from rag_platform.services.readiness import Check, Readiness
from rag_platform.settings import get_settings


def build_readiness() -> Readiness:
    s = get_settings()
    redis = Redis.from_url(
        s.redis_url, decode_responses=True, socket_connect_timeout=0.5, socket_timeout=0.5
    )

    async def postgres() -> None:  # the API's own DSN (rag_svc), never an owner credential
        async with await psycopg.AsyncConnection.connect(
            normalize_dsn(s.database_url), connect_timeout=1
        ) as conn:
            await conn.execute("SELECT 1")

    async def redis_ping() -> None:
        await redis.ping()

    async def dbadmin() -> None:
        if not await redis.exists(ALIVE_KEY):
            raise LookupError("no heartbeat")

    checks: dict[str, Check] = {"postgres": postgres, "redis": redis_ping, "dbadmin": dbadmin}
    if resolve_embedding_backend(s) == "fastembed":  # real mode: models must load from cache

        async def embedder() -> None:
            await warm_up(s)  # instant once loaded; raises EmbedderUnavailable otherwise

        checks["embedder"] = embedder
    return Readiness(checks)


def get_readiness(request: Request) -> Readiness:
    """One Readiness (lock, cache, Redis client) per app, created on first probe so the Redis
    client binds to the serving event loop; apps and tests never share it."""
    state = request.app.state
    if getattr(state, "readiness", None) is None:
        state.readiness = build_readiness()
    out: Readiness = state.readiness
    return out
