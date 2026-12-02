"""Shared psycopg helper: one transaction per call, role and tenant set per transaction.

ADR-0011. The app login (`rag_svc`) can use an in-process pool (`open_pool`, opened by the app
lifespan and the worker); without an open pool, or with DB_POOL_ENABLED=false, every call connects
directly through the same code. Role and tenant are transaction-local only (`SET LOCAL ROLE`,
`set_config(..., true)`), so commit or rollback returns a connection to its login with no tenant.
Owner and admin connections (`role=None`) are never pooled and share no code path with the pool.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from time import perf_counter
from typing import Any

import psycopg
import structlog
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import TransactionStatus
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolClosed, PoolTimeout

from rag_platform.db_pool_settings import DbPoolSettings, get_db_pool_settings
from rag_platform.domain.errors import AppError, UpstreamUnavailable, ValidationFailed
from rag_platform.metrics import (
    DB_POOL_AVAILABLE,
    DB_POOL_CHECKOUT,
    DB_POOL_DISCARDS,
    DB_POOL_SIZE,
    DB_POOL_TIMEOUTS,
    DB_POOL_WAITING,
)

SET_TENANT = "SELECT set_config('app.tenant_id', %s, true)"
RESET_SESSION = "RESET ALL; RESET ROLE; RESET SESSION AUTHORIZATION"
PROBE = "SELECT current_user AS u, current_setting('app.tenant_id', true) AS t"
POOL_LABEL = "app"

Conn = psycopg.AsyncConnection[dict[str, Any]]
log = structlog.get_logger()


class PoolLeakError(RuntimeError):
    """A returned connection carried another user or a tenant: it is discarded, never reused."""


@dataclass
class _Entry:
    pool: AsyncConnectionPool[Conn]
    user: str
    slots: asyncio.Semaphore  # request-scoped connections allowed at once: max_size - 1
    wait_s: float


_POOLS: dict[str, _Entry] = {}


@dataclass(frozen=True)
class _Bounds:
    statement_ms: int  # server-side `statement_timeout` for the session (a slow query)
    deadline_s: float  # client-side cap on one `tx` block (a stalled server never answers)


# DSNs whose app-role connections are bounded: only the API registers one (`bounded=True`).
# The worker and the owner/admin paths are long-running by design and stay unbounded.
_BOUNDS: dict[str, _Bounds] = {}


def normalize_dsn(dsn: str) -> str:
    return dsn.replace("postgresql+psycopg://", "postgresql://")


def _discard_counter(reason: str) -> None:
    DB_POOL_DISCARDS.labels(pool=POOL_LABEL, reason=reason).inc()


def make_reset(expected_user: str, verify: bool) -> Any:
    """Pool `reset` callback: optionally verify, then clear session state in ONE round trip:
    `RESET ALL` (settings and custom GUCs such as app.tenant_id; it does NOT reset `role` or
    `session_authorization`, which are GUC_NO_RESET_ALL), `RESET ROLE` and
    `RESET SESSION AUTHORIZATION` (back to the login). Not DISCARD ALL: psycopg tracks
    server-side prepared statements, and DISCARD ALL would drop them behind its back."""

    async def reset(conn: Conn) -> None:
        if conn.info.transaction_status != TransactionStatus.IDLE:
            _discard_counter("not_idle")
            raise PoolLeakError("connection not idle on release")
        if verify:
            row = await (await conn.execute(PROBE)).fetchone()
            await conn.commit()
            if row is None or row["u"] != expected_user or row["t"]:
                _discard_counter("verify_failed")
                log.error("db_pool_verify_failed")  # fixed text: never the user or tenant value
                raise PoolLeakError("connection state leaked across requests")
        await conn.execute(RESET_SESSION)
        await conn.commit()

    return reset


def _startup_options(b: _Bounds) -> str:
    # Startup options become the session default, so `RESET ALL` on release keeps them.
    return f"-c statement_timeout={b.statement_ms}"


async def open_pool(
    dsn: str, settings: DbPoolSettings | None = None, *, bounded: bool = False
) -> bool:
    """Open the app pool for `dsn` (idempotent). Returns False when pooling is disabled.

    Refuses a DSN whose login is not `db_pool_expected_user`, so an owner or superuser DSN can
    never be pooled. The error never echoes the DSN."""
    s = settings or get_db_pool_settings()
    key = normalize_dsn(dsn)
    bounds = _Bounds(s.db_statement_timeout_ms, s.db_request_deadline_s) if bounded else None
    if bounds is not None:
        _BOUNDS[key] = bounds
    if not s.db_pool_enabled:
        return False
    if key in _POOLS:
        return True
    user = str(conninfo_to_dict(key).get("user") or "")
    if user != s.db_pool_expected_user:
        raise ValueError("pool refused: the DSN login is not DB_POOL_EXPECTED_USER")
    verify = s.db_pool_verify_on_release
    if verify is None:
        from rag_platform.settings import get_settings

        verify = get_settings().app_env != "prod"
    pool: AsyncConnectionPool[Conn] = AsyncConnectionPool(
        key,
        kwargs={
            "row_factory": dict_row,
            "prepare_threshold": None,
            **({"options": _startup_options(bounds)} if bounds else {}),
        },
        min_size=s.db_pool_min_size,
        max_size=s.db_pool_max_size,
        timeout=s.db_pool_acquire_timeout_s,
        max_idle=s.db_pool_max_idle_s,
        max_lifetime=s.db_pool_max_lifetime_s,
        reset=make_reset(user, verify),
        name=POOL_LABEL,
        open=False,
    )
    await pool.open(wait=False)
    _POOLS[key] = _Entry(
        pool, user, asyncio.Semaphore(max(1, s.db_pool_max_size - 1)), s.db_pool_acquire_timeout_s
    )
    return True


async def close_pools() -> None:
    entries = list(_POOLS.values())
    _POOLS.clear()
    _BOUNDS.clear()
    for e in entries:
        await e.pool.close()


def pool_stats(dsn: str) -> dict[str, int]:
    e = _POOLS.get(normalize_dsn(dsn))
    return dict(e.pool.get_stats()) if e else {}


def _gauges(e: _Entry) -> None:
    st = e.pool.get_stats()
    DB_POOL_SIZE.labels(pool=POOL_LABEL).set(st.get("pool_size", 0))
    DB_POOL_AVAILABLE.labels(pool=POOL_LABEL).set(st.get("pool_available", 0))
    DB_POOL_WAITING.labels(pool=POOL_LABEL).set(st.get("requests_waiting", 0))


async def _enter(conn: Conn, role: str | None, tenant_id: str | None) -> None:
    """Both statements are transaction-local: commit or rollback undoes them."""
    if role:
        # role is configuration, never input, and is quoted with sql.Identifier
        # nosemgrep: sqlalchemy-execute-raw-query
        await conn.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(role)))
    if tenant_id is not None:
        await conn.execute(SET_TENANT, (tenant_id,))


async def _give_back(e: _Entry, conn: Conn, reason: str | None) -> None:
    if reason is None:
        if conn.closed:
            reason = "bad_state"
        elif conn.info.transaction_status != TransactionStatus.IDLE:
            reason = "not_idle"
    if reason is not None:
        _discard_counter(reason)
        try:
            await conn.close()
        except Exception:  # noqa: BLE001  (a broken socket must not mask the original error)
            log.warning("db_pool_close_failed")
    await e.pool.putconn(conn)  # a closed connection is dropped and replaced by the pool
    _gauges(e)


@asynccontextmanager
async def request_slot(dsn: str) -> AsyncIterator[None]:
    """Admission for a request that holds a pooled connection while nested `tx` calls (stores,
    trace writes) need a second one. At most `max_size - 1` requests hold one at a time, so at
    least one connection is always free for a holder to finish: no hold-and-wait deadlock.
    Waiting longer than the acquire timeout is a 503 like any pool timeout. No-op without a pool."""
    e = _POOLS.get(normalize_dsn(dsn))
    if e is None:
        yield
        return
    try:
        await asyncio.wait_for(e.slots.acquire(), e.wait_s)
    except TimeoutError as exc:
        DB_POOL_TIMEOUTS.labels(pool=POOL_LABEL).inc()
        raise UpstreamUnavailable("database connection pool exhausted", retry_after=1) from exc
    try:
        yield
    finally:
        e.slots.release()


async def _clean_after_app_error(e: _Entry, conn: Conn) -> str | None:
    """A business error (404, 409, ...) is not a connection fault. Roll back, probe the login and
    the tenant GUC whatever DB_POOL_VERIFY_ON_RELEASE says, and keep the connection only if it is
    verifiably clean. Returns None (reusable), or the discard reason. Any doubt discards."""
    try:
        if conn.closed:
            return "bad_state"
        await conn.rollback()
        row = await (await conn.execute(PROBE)).fetchone()
        await conn.rollback()
    except Exception:  # noqa: BLE001  (a broken connection is discarded below)
        return "error"
    if row is None or row["u"] != e.user or row["t"]:
        return "verify_failed"
    return None


@asynccontextmanager
async def _pooled(e: _Entry, role: str | None, tenant_id: str | None) -> AsyncIterator[Conn]:
    t0 = perf_counter()
    try:
        conn = await e.pool.getconn()
    except (PoolTimeout, PoolClosed) as exc:
        DB_POOL_TIMEOUTS.labels(pool=POOL_LABEL).inc()
        _gauges(e)
        raise UpstreamUnavailable("database connection pool exhausted", retry_after=1) from exc
    DB_POOL_CHECKOUT.labels(pool=POOL_LABEL).observe(perf_counter() - t0)
    reason: str | None = None
    try:
        await _enter(conn, role, tenant_id)
        yield conn
        await conn.commit()
    except BaseException as exc:  # incl. CancelledError: never return a connection mid-failure
        if isinstance(exc, asyncio.CancelledError):
            reason = "cancelled"
        elif isinstance(exc, AppError) and not conn.closed:
            probe = asyncio.ensure_future(_clean_after_app_error(e, conn))
            try:
                reason = await asyncio.shield(probe)
            except asyncio.CancelledError:
                # Cancelled while probing: the probe must not outlive this block and touch a
                # connection that went back to the pool. Cancel it, and close (not return) the
                # connection below.
                reason = "cancelled"
                probe.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await asyncio.wait({probe})
                raise
        else:
            reason = "error"
        raise
    finally:
        await asyncio.shield(_give_back(e, conn, reason))


@asynccontextmanager
async def tx(
    dsn: str, *, role: str | None = "rag_app", tenant_id: str | None = None
) -> AsyncIterator[Conn]:
    """Commits on success, rolls back on any exception. `role` is configuration, never input.

    `tenant_id=None` sets no tenant (RLS then shows nothing); an empty or blank tenant id is
    rejected with ValidationFailed because '' is not a tenant and must never reach the GUC.
    `role=None` (owner or admin DSN) always connects directly and never touches the pool.
    Role and tenant last for ONE transaction: a `conn.commit()` inside the block ends them, so
    later statements run as the login with no tenant (RLS shows nothing). That fails closed, but
    callers should commit last (tests/integration/test_pg_pool.py pins this).
    """
    if tenant_id is not None and not tenant_id.strip():
        raise ValidationFailed("tenant_id must not be empty")
    key = normalize_dsn(dsn)
    bounds = _BOUNDS.get(key) if role else None
    if bounds is None:
        async with _tx(key, role, tenant_id, None) as conn:
            yield conn
        return
    timer = asyncio.timeout(bounds.deadline_s)
    try:
        async with timer, _tx(key, role, tenant_id, bounds) as conn:
            yield conn
    except TimeoutError as exc:
        if not timer.expired():
            raise
        DB_POOL_TIMEOUTS.labels(pool=POOL_LABEL).inc()
        raise UpstreamUnavailable("database timed out", retry_after=5) from exc


@asynccontextmanager
async def _tx(
    key: str, role: str | None, tenant_id: str | None, bounds: _Bounds | None
) -> AsyncIterator[Conn]:
    entry = _POOLS.get(key) if role else None
    if entry is not None:
        async with _pooled(entry, role, tenant_id) as conn:
            yield conn
        return
    extra: dict[str, Any] = {"options": _startup_options(bounds)} if bounds else {}
    async with await psycopg.AsyncConnection.connect(key, row_factory=dict_row, **extra) as conn:
        await _enter(conn, role, tenant_id)
        yield conn
