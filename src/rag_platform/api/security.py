"""FastAPI auth dependencies: principal, role guard, tenant-scoped DB session (docs/auth.md)."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from functools import lru_cache
from typing import Annotated, Any

import psycopg
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from rag_platform.adapters._pg import SET_TENANT, request_slot, tx
from rag_platform.auth.rbac import ROUTE_ROLES, allows
from rag_platform.auth.tokens import Principal, decode_token
from rag_platform.auth.users import InMemoryUserStore, build_store, resolve_seed_password
from rag_platform.domain.errors import Forbidden, Unauthenticated
from rag_platform.settings import get_settings

bearer = HTTPBearer(scheme_name="BearerAuth", auto_error=False)

Conn = psycopg.AsyncConnection[dict[str, Any]]


async def get_current_principal(
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> Principal:
    """401 unless the request carries a valid, unexpired bearer token for this service."""
    if creds is None or creds.scheme.lower() != "bearer" or not creds.credentials:
        raise Unauthenticated("missing or invalid credentials")
    return decode_token(creds.credentials, get_settings().jwt_signing_key)


async def get_optional_principal(request: Request) -> Principal | None:
    """The caller when a valid bearer token is present, else None (never raises).

    Reads the header directly so the route's OpenAPI entry does not gain a security requirement."""
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    try:
        return decode_token(token.strip(), get_settings().jwt_signing_key)
    except Unauthenticated:
        return None


def require_role(*roles: str) -> Callable[..., Awaitable[Principal]]:
    """Dependency factory: 403 unless the principal holds one of `roles` (or a role that
    contains it, see auth.rbac). Use it in a route's `dependencies=[...]`."""

    async def guard(principal: Annotated[Principal, Depends(get_current_principal)]) -> Principal:
        if not allows(principal.roles, roles):
            raise Forbidden("role not allowed")
        return principal

    return guard


def route_guard(operation_id: str) -> Callable[..., Awaitable[Principal]]:
    """Guard built from the ROUTE_ROLES matrix. An unlisted operation fails at import time."""
    roles = ROUTE_ROLES[operation_id]
    if roles is None:
        return get_current_principal
    return require_role(*roles)


class TenantContext:
    """A transaction bound to the caller's tenant (RLS applies) plus the caller's labels.

    `release()` commits and hands the connection back (a route calls it before a slow model call so
    a pooled connection is never held across generation); `reacquire()` opens a fresh transaction
    for the same tenant when the route needs the database again. While released, `conn` raises
    instead of exposing a connection that now belongs to the pool. `principal` is read-only."""

    def __init__(
        self,
        conn: Conn,
        principal: Principal,
        labels: frozenset[str],
        stack: AsyncExitStack | None = None,
    ) -> None:
        self._conn: Conn | None = conn
        self._principal = principal
        self.labels = labels
        self._stack = stack

    @property
    def principal(self) -> Principal:
        return self._principal

    @property
    def conn(self) -> Conn:
        if self._conn is None:
            raise RuntimeError("connection released: call reacquire() first")
        return self._conn

    @property
    def held(self) -> bool:
        return self._conn is not None

    async def release(self) -> None:
        stack, self._stack = self._stack, None
        if stack is not None:
            self._conn = None  # before the connection goes back: nothing can use it after
            await stack.aclose()  # commits, returns the connection

    async def reacquire(self) -> None:
        if self._conn is not None:
            return
        stack = AsyncExitStack()
        try:
            conn = await _hold(stack, self._principal.tenant_id)
        except BaseException:
            await stack.aclose()
            raise
        self._conn, self._stack = conn, stack


async def load_labels(conn: Conn, roles: frozenset[str]) -> frozenset[str]:
    cur = await conn.execute(
        "SELECT DISTINCT label FROM role_labels WHERE role = ANY(%s)", (sorted(roles),)
    )
    return frozenset(r["label"] for r in await cur.fetchall())


async def _hold(stack: AsyncExitStack, tenant_id: str) -> Conn:
    """Admission slot first (see `request_slot`), then the tenant transaction."""
    dsn = get_settings().database_url
    await stack.enter_async_context(request_slot(dsn))
    return await stack.enter_async_context(tx(dsn, tenant_id=tenant_id))


async def tenant_session(
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> AsyncIterator[TenantContext]:
    """One connection and transaction per request as role rag_app with app.tenant_id set
    transaction-locally (SET LOCAL). Commits on success, rolls back on error. The route may
    `release()` the connection early (before generation) and `reacquire()` it later."""
    stack = AsyncExitStack()
    try:
        conn = await _hold(stack, principal.tenant_id)
    except BaseException:
        await stack.aclose()
        raise
    ctx = TenantContext(conn, principal, frozenset(), stack)
    try:
        ctx.labels = await load_labels(conn, principal.roles)
        yield ctx
    except BaseException as exc:
        held, ctx._stack = ctx._stack, None
        if held is not None:
            ctx._conn = None
            await held.__aexit__(type(exc), exc, exc.__traceback__)
        raise
    await ctx.release()


async def bind_tenant(conn: Conn, tenant_id: str) -> None:
    """For a pooled connection already inside a transaction: SET LOCAL app.tenant_id.
    The setting vanishes at commit/rollback, so the next borrower starts with no tenant."""
    if not tenant_id.strip():
        raise Unauthenticated("invalid tenant")
    await conn.execute(SET_TENANT, (tenant_id,))


@lru_cache
def get_user_store() -> InMemoryUserStore:
    return build_store(resolve_seed_password(app_env=get_settings().app_env))
