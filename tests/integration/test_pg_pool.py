# ruff: noqa: F811, S311
"""ADR-0011 step 1: pooled connections never carry a tenant or a role into the next request."""

import asyncio
import contextlib
import random
import re
from pathlib import Path

import psycopg
import pytest
from pool_helpers import PROBE, TENANTS, discards, open_app_pool, sample, settle  # noqa: F401
from test_policy_tables import dsn  # noqa: F401

from rag_platform.adapters import _pg
from rag_platform.adapters._pg import open_pool, tx
from rag_platform.domain.errors import NotFound, UpstreamUnavailable, ValidationFailed

pytestmark = pytest.mark.integration
SRC = Path(__file__).resolve().parents[2] / "src"
LIST = "SELECT job_id, tenant_id FROM ingest_jobs"


async def _clean(d: str) -> dict[str, str | None]:
    """What the next borrower sees: the pool's own connection, no role, no tenant."""
    async with _pg._POOLS[_pg.normalize_dsn(d)].pool.connection() as c:
        row = await (await c.execute(PROBE)).fetchone()
        assert row is not None
        return {"u": row["u"], "t": row["t"]}


async def test_sequential_tenants_on_one_connection_never_mix(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1)
    pids, seen = [], {}
    for t in (TENANTS[0], TENANTS[1], TENANTS[0]):
        async with tx(d, tenant_id=t) as c:
            pids.append(c.info.backend_pid)
            seen[t] = {r["tenant_id"] for r in await (await c.execute(LIST)).fetchall()}
            assert (await (await c.execute(PROBE)).fetchone())["t"] == t
        await settle(d)
    assert len(set(pids)) == 1  # the same server connection served every tenant
    assert seen == {TENANTS[0]: {TENANTS[0]}, TENANTS[1]: {TENANTS[1]}}
    rest = await _clean(d)
    assert not rest["t"]  # '' or NULL: no tenant
    assert rest["u"] == _pg._POOLS[_pg.normalize_dsn(d)].user  # login, not rag_app


async def test_concurrent_tenants_on_few_connections_never_see_each_other(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=3, db_pool_acquire_timeout_s=10)
    bad: list[str] = []

    async def one(i: int) -> None:
        t = TENANTS[i % 3]
        async with tx(d, tenant_id=t) as c:
            await asyncio.sleep(random.random() / 50)  # interleave with the other tasks
            rows = await (await c.execute(LIST)).fetchall()
            got = await (await c.execute(PROBE)).fetchone()
            if {r["tenant_id"] for r in rows} != {t} or got["t"] != t or got["u"] != "rag_app":
                bad.append(t)

    await asyncio.gather(*(one(i) for i in range(60)))
    assert bad == []
    await settle(d, 1)


async def test_error_after_set_local_discards_and_next_borrower_is_clean(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    before = discards("error")
    with pytest.raises(RuntimeError):
        async with tx(d, tenant_id=TENANTS[0]) as c:
            await c.execute("SELECT 1")
            raise RuntimeError("boom")
    assert discards("error") == before + 1
    rest = await _clean(d)
    assert not rest["t"]
    assert rest["u"] == _pg._POOLS[_pg.normalize_dsn(d)].user


async def test_cancelled_request_mid_query_discards_the_connection(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    before, started = discards("cancelled"), asyncio.Event()

    async def request() -> None:
        async with tx(d, tenant_id=TENANTS[0]) as c:
            started.set()
            await c.execute("SELECT pg_sleep(10)")

    task = asyncio.create_task(request())
    await started.wait()
    await asyncio.sleep(0.1)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert discards("cancelled") == before + 1
    rest = await _clean(d)
    assert not rest["t"]


async def test_statement_timeout_discards_and_a_leaked_session_setting_is_reset(
    open_app_pool,
) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    before = discards("error")
    with pytest.raises(psycopg.errors.QueryCanceled):
        async with tx(d, tenant_id=TENANTS[0]) as c:
            await c.execute("SET LOCAL statement_timeout = 100")
            await c.execute("SELECT pg_sleep(5)")
    assert discards("error") == before + 1
    # A buggy caller sets a session-level option and returns normally: RESET ALL clears it.
    async with tx(d, tenant_id=TENANTS[0]) as c:
        await c.execute("SET statement_timeout = 7")
    await settle(d)
    async with _pg._POOLS[_pg.normalize_dsn(d)].pool.connection() as c:
        row = await (await c.execute("SHOW statement_timeout")).fetchone()
    assert row["statement_timeout"] == "0"


@pytest.mark.parametrize(
    "plant",
    [
        "SELECT set_config('app.tenant_id', 'leaked', false)",
        "SET ROLE rag_app",
    ],
)
async def test_verify_on_release_catches_a_planted_leak(open_app_pool, plant: str) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    before = discards("verify_failed")
    async with tx(d, tenant_id=TENANTS[0]) as c:
        await c.execute(plant)  # session-level: survives the commit
    for _ in range(200):
        if discards("verify_failed") > before:
            break
        await asyncio.sleep(0.01)
    assert discards("verify_failed") == before + 1
    rest = await _clean(d)
    assert not rest["t"]
    assert rest["u"] == _pg._POOLS[_pg.normalize_dsn(d)].user


async def test_connection_returned_inside_a_transaction_is_discarded(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    entry = _pg._POOLS[_pg.normalize_dsn(d)]
    before = discards("not_idle")
    conn = await entry.pool.getconn()
    await conn.execute("SELECT 1")  # psycopg opened a transaction and nobody ended it
    await _pg._give_back(entry, conn, None)
    assert discards("not_idle") == before + 1
    assert conn.closed
    assert not (await _clean(d))["t"]


def test_source_has_no_session_level_role_or_tenant_setting() -> None:
    offenders = []
    for f in SRC.rglob("*.py"):
        text = f.read_text()
        for m in re.finditer(r"(?<![A-Za-z])SET (ROLE|SESSION AUTHORIZATION)", text):
            offenders.append(f"{f.name}: {text[m.start() : m.end() + 20]!r}")
        for m in re.finditer(r"set_config\(([^)]*)\)", text):
            if not m.group(1).strip().endswith("true"):
                offenders.append(f"{f.name}: set_config({m.group(1)})")
    assert offenders == []


async def test_blank_tenant_is_rejected_before_checkout(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1)
    n = _pg.pool_stats(d).get("requests_num", 0)
    for blank in ("", "   "):
        with pytest.raises(ValidationFailed):
            async with tx(d, tenant_id=blank):
                pass
    assert _pg.pool_stats(d).get("requests_num", 0) == n


async def test_owner_connections_never_touch_the_pool(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1)
    n = _pg.pool_stats(d).get("requests_num", 0)
    async with tx(d, role=None) as c:  # same DSN, role=None: a direct connection
        row = await (await c.execute("SELECT current_user AS u")).fetchone()
        assert row["u"] == _pg._POOLS[_pg.normalize_dsn(d)].user  # no role was set
        assert c.pgconn.transaction_status is not None
    assert _pg.pool_stats(d).get("requests_num", 0) == n
    assert not hasattr(_pg, "open_owner_pool")


async def test_pool_refuses_a_dsn_whose_login_is_not_the_configured_one(dsn) -> None:
    s = _pg.get_db_pool_settings().model_copy(update={"db_pool_expected_user": "rag_svc"})
    with pytest.raises(ValueError) as e:
        await open_pool(dsn, s)
    assert "postgres" not in str(e.value) and "@" not in str(e.value)  # never echoes the DSN
    assert _pg._POOLS == {}


async def test_disabled_pool_means_direct_connects(dsn) -> None:
    s = _pg.get_db_pool_settings().model_copy(update={"db_pool_enabled": False})
    assert await open_pool(dsn, s) is False
    async with tx(dsn, tenant_id=TENANTS[0]) as c:
        assert (await (await c.execute(PROBE)).fetchone())["t"] == TENANTS[0]
    assert _pg._POOLS == {}


async def test_pooled_connections_do_not_use_server_side_prepared_statements(
    open_app_pool,
) -> None:
    d = await open_app_pool(db_pool_max_size=1)
    async with tx(d, tenant_id=TENANTS[0]) as c:
        assert c.prepare_threshold is None


async def test_exhausted_pool_times_out_as_503_and_recovers(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=2, db_pool_acquire_timeout_s=0.3)
    before = sample("db_pool_timeouts_total", pool="app")
    async with tx(d, tenant_id=TENANTS[0]), tx(d, tenant_id=TENANTS[1]):
        t0 = asyncio.get_running_loop().time()
        with pytest.raises(UpstreamUnavailable) as e:
            async with tx(d, tenant_id=TENANTS[2]):
                pass
        assert asyncio.get_running_loop().time() - t0 < 1.5
        assert e.value.status_code == 503 and e.value.code == "dependency_unavailable"
        assert e.value.retry_after
    assert sample("db_pool_timeouts_total", pool="app") == before + 1
    async with tx(d, tenant_id=TENANTS[2]) as c:  # recovered
        assert {r["tenant_id"] for r in await (await c.execute(LIST)).fetchall()} == {TENANTS[2]}


async def test_pool_metric_labels_are_bounded(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1)
    async with tx(d, tenant_id=TENANTS[0]):
        pass
    from prometheus_client import REGISTRY

    for fam in REGISTRY.collect():
        if not fam.name.startswith("db_pool"):
            continue
        for s in fam.samples:
            assert set(s.labels) <= {"pool", "reason", "le"}
            assert s.labels["pool"] == "app"
            assert s.labels.get("reason", "cancelled") in _pg_reasons()


def _pg_reasons() -> tuple[str, ...]:
    from rag_platform.metrics import DISCARD_REASONS

    return DISCARD_REASONS


async def test_business_error_returns_a_verified_clean_connection(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    errors, verify = discards("error"), discards("verify_failed")
    pids = []
    for _ in range(3):
        with pytest.raises(NotFound):
            async with tx(d, tenant_id=TENANTS[0]) as c:
                pids.append(c.info.backend_pid)
                raise NotFound("nope")
        await settle(d)
    assert len(set(pids)) == 1  # no churn: the same connection came back each time
    assert (discards("error"), discards("verify_failed")) == (errors, verify)
    assert not (await _clean(d))["t"]


async def test_business_error_on_a_tainted_connection_is_still_discarded(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    before = discards("verify_failed")
    with pytest.raises(NotFound):
        async with tx(d, tenant_id=TENANTS[0]) as c:
            await c.execute("SELECT set_config('app.tenant_id', 'leaked', false)")
            await c.commit()  # the session-level value survives
            raise NotFound("nope")
    assert discards("verify_failed") == before + 1
    assert not (await _clean(d))["t"]


async def test_commit_inside_a_block_drops_role_and_tenant_fail_closed(open_app_pool) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    async with tx(d, tenant_id=TENANTS[0]) as c:
        await c.commit()
        row = await (await c.execute(PROBE)).fetchone()
    assert row["u"] != "rag_app" and not row["t"]  # no tenant: RLS would show no rows


@pytest.mark.parametrize("plant", ["SET ROLE rag_app", "SET SESSION AUTHORIZATION rag_app"])
async def test_reset_clears_a_planted_role_even_with_verify_off(open_app_pool, plant: str) -> None:
    """Verify-on-release is OFF (the production default): RESET ALL alone leaves `role` and
    `session_authorization` in place, so the reset itself must clear them."""
    d = await open_app_pool(
        db_pool_max_size=1, db_pool_acquire_timeout_s=5, db_pool_verify_on_release=False
    )
    before = discards("verify_failed")
    async with tx(d, tenant_id=TENANTS[0]) as c:
        await c.execute(plant)  # session-level: survives the commit
        await c.execute("SELECT set_config('app.tenant_id', 'leaked', false)")
    await settle(d)
    async with _pg._POOLS[_pg.normalize_dsn(d)].pool.connection() as c:
        row = await (
            await c.execute("SELECT session_user AS s, " + PROBE[len("SELECT ") :])
        ).fetchone()
    assert row["u"] == row["s"] == _pg._POOLS[_pg.normalize_dsn(d)].user  # the login, no role
    assert not row["t"]
    assert discards("verify_failed") == before  # nothing was caught by the probe: the reset did it


async def test_cancel_during_the_clean_probe_closes_the_connection(
    open_app_pool, monkeypatch: pytest.MonkeyPatch
) -> None:
    d = await open_app_pool(db_pool_max_size=1, db_pool_acquire_timeout_s=5)
    entry = _pg._POOLS[_pg.normalize_dsn(d)]
    probing, ran_after = asyncio.Event(), []
    seen: dict[str, object] = {}

    async def slow_probe(e: object, conn: object) -> None:
        seen["conn"] = conn
        seen["pid"] = conn.info.backend_pid  # type: ignore[attr-defined]
        probing.set()
        try:
            await asyncio.sleep(30)
        finally:
            ran_after.append(entry.pool.get_stats().get("pool_available", 0))
        return None

    monkeypatch.setattr(_pg, "_clean_after_app_error", slow_probe)
    before = discards("cancelled")

    async def request() -> None:
        async with tx(d, tenant_id=TENANTS[0]):
            raise NotFound("nope")

    task = asyncio.create_task(request())
    await probing.wait()
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
    assert discards("cancelled") == before + 1
    assert seen["conn"].closed  # type: ignore[attr-defined]  # closed, never returned
    assert ran_after == [0]  # the probe was cancelled before the connection reached the pool
    monkeypatch.undo()
    async with tx(d, tenant_id=TENANTS[1]) as c:  # the next borrower gets a different connection
        assert c.info.backend_pid != seen["pid"]
        assert (await (await c.execute(PROBE)).fetchone())["t"] == TENANTS[1]
