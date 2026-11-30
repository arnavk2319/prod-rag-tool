"""Shared fixtures for the connection-pool tests (ADR-0011): real Postgres, a pool per test."""

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

import psycopg
import pytest
from prometheus_client import REGISTRY
from psycopg.conninfo import conninfo_to_dict
from test_policy_tables import dsn  # noqa: F401  (re-exported: migrated throwaway database)

from rag_platform.adapters import _pg
from rag_platform.db_pool_settings import DbPoolSettings

TENANTS = ("t-alpha", "t-beta", "t-gamma")
PROBE = "SELECT current_user AS u, current_setting('app.tenant_id', true) AS t"


def pool_settings(**kw: Any) -> DbPoolSettings:
    """Verify-on-release is on, as in CI. The login is whatever the throwaway DB gives us."""
    kw.setdefault("db_pool_verify_on_release", True)
    return DbPoolSettings(**kw)


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def discards(reason: str) -> float:
    return sample("db_pool_discards_total", pool="app", reason=reason)


def seed_jobs(dsn_: str) -> None:
    with psycopg.connect(dsn_, autocommit=True) as c:
        for t in TENANTS:
            for i in range(3):
                c.execute(
                    "INSERT INTO ingest_jobs (job_id, tenant_id) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    (f"{t}-job-{i}", t),
                )


async def settle(dsn_: str, want_available: int = 1) -> None:
    """The pool resets a returned connection in a worker task: wait for it to finish."""
    for _ in range(200):
        if _pg.pool_stats(dsn_).get("pool_available", 0) >= want_available:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("pool never settled")


@pytest.fixture
async def open_app_pool(dsn: str) -> AsyncIterator[Callable[..., Any]]:  # noqa: F811
    """`await open_app_pool(max_size=1)` opens the pool for the test database."""
    seed_jobs(dsn)
    user = str(conninfo_to_dict(dsn)["user"])

    async def _open(**kw: Any) -> str:
        kw.setdefault("db_pool_min_size", 0)
        kw.setdefault("db_pool_expected_user", user)
        assert await _pg.open_pool(dsn, pool_settings(**kw))
        return dsn

    yield _open
    await _pg.close_pools()
