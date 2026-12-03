# ruff: noqa: F811
"""T-073: API bounds on a real Postgres: statement_timeout survives release, RLS holds."""

import time

import psycopg
import pytest
from pool_helpers import PROBE, TENANTS, pool_settings, seed_jobs, settle  # noqa: F401
from psycopg.conninfo import conninfo_to_dict
from test_policy_tables import dsn  # noqa: F401

from rag_platform.adapters import _pg
from rag_platform.adapters._pg import open_pool, tx

pytestmark = pytest.mark.integration
SHOW = "SELECT current_setting('statement_timeout') AS v"


async def _show(c: psycopg.AsyncConnection) -> str:  # type: ignore[type-arg]
    row = await (await c.execute(SHOW)).fetchone()
    return str(row["v"])  # type: ignore[index]


async def test_statement_timeout_is_the_session_default_after_release(dsn) -> None:
    seed_jobs(dsn)
    user = str(conninfo_to_dict(dsn)["user"])
    s = pool_settings(
        db_pool_min_size=0, db_pool_max_size=2, db_pool_expected_user=user,
        db_statement_timeout_ms=300, db_request_deadline_s=10,
    )  # fmt: skip
    assert await open_pool(dsn, s, bounded=True)
    try:
        for t in (TENANTS[0], TENANTS[1], TENANTS[0]):  # reuse after RESET ALL on release
            async with tx(dsn, tenant_id=t) as c:
                assert await _show(c) == "300ms"
                got = await (await c.execute(PROBE)).fetchone()
                assert got["t"] == t and got["u"] == "rag_app"  # SET LOCAL ROLE and tenant hold
                rows = await (await c.execute("SELECT tenant_id FROM ingest_jobs")).fetchall()
                assert {r["tenant_id"] for r in rows} == {t}  # RLS still filters
            await settle(dsn)
        t0 = time.perf_counter()
        with pytest.raises(psycopg.errors.QueryCanceled):
            async with tx(dsn, tenant_id=TENANTS[0]) as c:
                await c.execute("SELECT pg_sleep(5)")
        assert time.perf_counter() - t0 < 3  # cancelled by Postgres, not waited out
        async with tx(dsn, tenant_id=TENANTS[0]) as c:  # the pool still serves
            assert await _show(c) == "300ms"
    finally:
        await _pg.close_pools()


async def test_unbounded_and_direct_paths(dsn) -> None:
    s = pool_settings(db_pool_enabled=False, db_statement_timeout_ms=400, db_request_deadline_s=10)
    assert await open_pool(dsn, s, bounded=True) is False  # no pool: direct connects, bounded
    try:
        async with tx(dsn, tenant_id=TENANTS[0]) as c:
            assert await _show(c) == "400ms"
        async with tx(dsn, role=None) as c:  # owner/admin path: never bounded
            assert await _show(c) == "0"
    finally:
        await _pg.close_pools()
    async with tx(dsn, tenant_id=TENANTS[0]) as c:  # not registered (worker): unbounded
        assert await _show(c) == "0"


@pytest.fixture
def env(dsn, monkeypatch):  # type: ignore[no-untyped-def]
    from tests.upload_helpers import make_env  # noqa: PLC0415

    monkeypatch.setenv("DB_POOL_ENABLED", "false")  # the throwaway login is not rag_svc
    _pg.get_db_pool_settings.cache_clear()
    yield from make_env(dsn)
    _pg.get_db_pool_settings.cache_clear()


def test_api_request_runs_under_the_bound_through_the_dependency_stack(env) -> None:  # type: ignore[no-untyped-def]
    """The deadline is entered in the request dependency and exits in the same task."""
    from tests.auth_helpers import bearer  # noqa: PLC0415
    from tests.upload_helpers import body  # noqa: PLC0415

    with env.client as client:  # runs the lifespan: bounds registered for the app DSN
        assert _pg._BOUNDS
        assert client.get("/v1/documents", headers=bearer("viewer")).status_code == 200
        r = client.post("/v1/documents", json=body(), headers=bearer("analyst"))
        assert r.status_code == 202
    assert not _pg._BOUNDS
