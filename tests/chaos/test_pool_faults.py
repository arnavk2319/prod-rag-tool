"""F-74..F-78: the app connection pool under fault (ADR-0011), real Postgres, in-process HTTP.

A starved, cancelled or contaminated pool must fail closed: 503 with Retry-After, the connection
discarded rather than reused, and no tenant or role visible to the next request.
"""

# ruff: noqa: F811
import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Any

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from pool_helpers import PROBE, TENANTS, discards, open_app_pool, sample, settle  # noqa: F401
from retrieval_helpers import EMB, OverlapReranker, service  # type: ignore[import-not-found]
from test_generation_chain import GOOD, Policies, chain  # type: ignore[import-not-found]

from rag_platform.adapters import _pg
from rag_platform.adapters._pg import tx
from rag_platform.adapters.sql_traces import SqlTraceWriter
from rag_platform.api.app import create_app
from rag_platform.api.chat_deps import get_generation_service
from rag_platform.api.errors import install_error_handlers
from rag_platform.api.security import get_user_store, tenant_session
from rag_platform.auth.seed import seed as seed_users
from rag_platform.auth.tokens import Principal
from rag_platform.generation_settings import GenerationSettings
from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.llm import LLMClient, MockProvider
from rag_platform.services.generation.service import GenerationService
from rag_platform.settings import get_settings
from tests.api.test_chat_db import VIEWER, Q, _docs, _nosleep  # noqa: PLC2701

pytestmark = pytest.mark.integration


def _app(d: str) -> FastAPI:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/state/{tenant}")
    async def state(tenant: str) -> dict[str, Any]:
        async with tx(d, tenant_id=tenant) as c:
            row = await (await c.execute(PROBE)).fetchone()
            jobs = await (await c.execute("SELECT tenant_id FROM ingest_jobs")).fetchall()
        return {
            "tenant": row["t"],
            "user": row["u"],
            "owners": sorted({j["tenant_id"] for j in jobs}),
        }

    @app.get("/slow/{tenant}")
    async def slow(tenant: str) -> dict[str, str]:
        async with tx(d, tenant_id=tenant) as c:
            await c.execute("SELECT pg_sleep(10)")
        return {}

    return app


@pytest.fixture
async def http() -> AsyncIterator[Any]:
    def make(d: str) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=_app(d), raise_app_exceptions=False),
            base_url="http://t",
        )

    yield make


async def test_pool_exhausted_is_503_with_retry_after_then_recovers(open_app_pool, http) -> None:
    """F-74"""
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=0.3)
    async with http(d) as c:
        async with tx(d, tenant_id=TENANTS[0]):  # the only connection is busy
            r = await c.get(f"/state/{TENANTS[1]}")
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "dependency_unavailable"
        assert r.headers["Retry-After"]
        assert "postgres" not in r.text and "@" not in r.text
        ok = await c.get(f"/state/{TENANTS[1]}")
        assert ok.status_code == 200 and ok.json()["owners"] == [TENANTS[1]]


async def test_request_cancelled_mid_query_leaves_the_next_request_clean(
    open_app_pool, http
) -> None:
    """F-75"""
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    before = discards("cancelled")
    async with http(d) as c:
        t = asyncio.create_task(c.get(f"/slow/{TENANTS[0]}"))
        await asyncio.sleep(0.5)  # the query is running on the only connection
        t.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await t
        for _ in range(200):
            if discards("cancelled") > before:
                break
            await asyncio.sleep(0.01)
        assert discards("cancelled") == before + 1
        r = await c.get(f"/state/{TENANTS[1]}")
    body = r.json()
    assert body["tenant"] == TENANTS[1] and body["owners"] == [TENANTS[1]]
    assert body["user"] == "rag_app"


async def test_contaminated_connection_is_caught_by_verify_on_release(open_app_pool) -> None:
    """F-76"""
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    before = discards("verify_failed")
    async with tx(d, tenant_id=TENANTS[0]) as c:
        await c.execute("SELECT set_config('app.tenant_id', %s, false)", (TENANTS[0],))
    for _ in range(200):
        if discards("verify_failed") > before:
            break
        await asyncio.sleep(0.01)
    assert discards("verify_failed") == before + 1
    async with tx(d, tenant_id=TENANTS[1]) as c:  # a fresh connection: nothing carried over
        rows = await (await c.execute("SELECT tenant_id FROM ingest_jobs")).fetchall()
    assert {r["tenant_id"] for r in rows} == {TENANTS[1]}


async def test_connection_is_released_before_a_slow_model_call(open_app_pool) -> None:
    """The mechanism behind F-77: a released context frees its connection and can reacquire."""
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=0.3)
    get_settings.cache_clear()
    p = Principal("u1", TENANTS[0], frozenset({"viewer"}))
    gen = tenant_session(p)
    try:
        ctx = await anext(gen)
        await ctx.release()  # what the chat route does before generation
        async with tx(d, tenant_id=TENANTS[1]) as c:  # served while the "model" is busy
            rows = await (await c.execute("SELECT tenant_id FROM ingest_jobs")).fetchall()
        assert {r["tenant_id"] for r in rows} == {TENANTS[1]}
        await settle(d)
        await ctx.reacquire()  # the store step takes a fresh transaction for the same tenant
        row = await (await ctx.conn.execute(PROBE)).fetchone()
        assert row["t"] == TENANTS[0]
    finally:
        with contextlib.suppress(StopAsyncIteration):
            await anext(gen)


async def test_requests_that_need_a_second_connection_cannot_deadlock_the_pool(
    open_app_pool,
) -> None:
    """F-78: 40 requests each hold a request connection, then open a nested one (as the stores
    and trace writer do) on a pool of 4: admission keeps one free, so all of them finish."""
    d = await open_app_pool(db_pool_max_size=4, db_pool_acquire_timeout_s=10)
    get_settings.cache_clear()

    async def request(i: int) -> str:
        p = Principal(f"u{i}", TENANTS[i % 3], frozenset({"viewer"}))
        gen = tenant_session(p)
        ctx = await anext(gen)
        try:
            await asyncio.sleep(0.01)
            async with tx(d, tenant_id=p.tenant_id) as nested:  # the second connection
                row = await (await nested.execute(PROBE)).fetchone()
            return str(row["t"])
        finally:
            with contextlib.suppress(StopAsyncIteration):
                await anext(gen)
            assert ctx is not None

    got = await asyncio.wait_for(asyncio.gather(*(request(i) for i in range(40))), 30)
    assert got == [TENANTS[i % 3] for i in range(40)]


async def test_chat_route_holds_no_connection_during_generation_or_the_cache_hit_trace(
    open_app_pool, dsn: str
) -> None:
    """F-77: while the model runs (miss) and while the cache-hit trace is written, the request
    holds neither a pooled connection nor an admission slot. Deleting the `ctx.release()` calls in
    the chat route fails this test."""
    get_settings.cache_clear()
    get_user_store.cache_clear()
    seed_users(dsn)
    _docs(dsn)
    d = await open_app_pool(db_pool_max_size=4, db_pool_acquire_timeout_s=5)
    entry = _pg._POOLS[_pg.normalize_dsn(d)]
    provider = MockProvider()
    provider._script = {None: [GOOD]}  # noqa: SLF001
    retrieval, _ = service(dsn, OverlapReranker(), min_score=1.0)
    svc = GenerationService(
        retrieval,
        LLMClient(chain(True), provider, sleep=_nosleep),
        policies=Policies(EMB.model_id, EMB.embedder_version),  # type: ignore[arg-type]
        settings=GenerationSettings(),
        guard_settings=GuardrailSettings(),
        traces=SqlTraceWriter(dsn),
    )
    seen: list[tuple[str, int, int]] = []

    async def holding(where: str) -> None:
        for _ in range(300):  # a returned connection is reset in a worker task: let it finish
            st = entry.pool.get_stats()
            if st.get("pool_size", 0) == st.get("pool_available", 0):
                break
            await asyncio.sleep(0.01)
        st = entry.pool.get_stats()
        seen.append((where, st["pool_size"] - st["pool_available"], 3 - entry.slots._value))  # noqa: SLF001

    real_answer, real_trace = svc.answer, svc.trace_cache_hit

    async def answer(*a: Any, **k: Any) -> Any:
        await holding("answer")
        return await real_answer(*a, **k)

    async def trace_cache_hit(*a: Any, **k: Any) -> Any:
        await holding("cache_hit_trace")
        return await real_trace(*a, **k)

    svc.answer, svc.trace_cache_hit = answer, trace_cache_hit  # type: ignore[method-assign]
    app = create_app()
    app.dependency_overrides[get_generation_service] = lambda: svc
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        for _ in range(2):  # first asks the model (miss), the second is a cache hit
            chat = (await c.post("/v1/chats", json={}, headers=VIEWER)).json()["id"]
            r = await c.post(f"/v1/chats/{chat}/messages", json={"content": Q}, headers=VIEWER)
            assert r.status_code == 200, r.text
    assert [w for w, _, _ in seen] == ["answer", "cache_hit_trace"]
    assert all(conns == 0 and slots == 0 for _, conns, slots in seen), seen


async def test_dead_pooled_connection_fails_one_request_then_the_pool_heals(
    open_app_pool, http
) -> None:
    """F-79: the pool has no per-checkout health check (it would cost a round trip on every hit),
    so after a database restart the first request on a stale connection fails; the connection is
    discarded and replaced and the next request works."""
    d = await open_app_pool(db_pool_max_size=2, db_pool_min_size=1, db_pool_acquire_timeout_s=5)
    async with http(d) as c:
        assert (await c.get(f"/state/{TENANTS[0]}")).status_code == 200  # warm: one pooled conn
        await settle(d)
        with psycopg.connect(d, autocommit=True) as admin:  # what a DB restart does to the pool
            admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        before = discards("error")
        first = await c.get(f"/state/{TENANTS[0]}")
        assert first.status_code == 503
        assert first.json()["error"]["code"] == "dependency_unavailable"
        assert discards("error") >= before + 1
        ok = None
        for _ in range(20):  # the replacement connection is made in the background
            ok = await c.get(f"/state/{TENANTS[1]}")
            if ok.status_code == 200:
                break
            await asyncio.sleep(0.25)
        assert ok is not None and ok.status_code == 200 and ok.json()["owners"] == [TENANTS[1]]
