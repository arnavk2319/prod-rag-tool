"""FastAPI auth dependencies: principal, role guard, tenant-scoped DB session (docs/auth.md)."""

from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any

import psycopg
from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from rag_platform.adapters._pg import SET_TENANT, tx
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


@dataclass(frozen=True)
class TenantContext:
    """A transaction bound to the caller's tenant (RLS applies) plus the caller's labels."""

    conn: Conn
    principal: Principal
    labels: frozenset[str]


async def load_labels(conn: Conn, roles: frozenset[str]) -> frozenset[str]:
    cur = await conn.execute(
        "SELECT DISTINCT label FROM role_labels WHERE role = ANY(%s)", (sorted(roles),)
    )
    return frozenset(r["label"] for r in await cur.fetchall())


async def tenant_session(
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> AsyncIterator[TenantContext]:
    """One connection and transaction per request as role rag_app with app.tenant_id set
    transaction-locally (set_config(..., true) = SET LOCAL). Commits on success."""
    async with tx(get_settings().database_url, tenant_id=principal.tenant_id) as conn:
        yield TenantContext(conn, principal, await load_labels(conn, principal.roles))


async def bind_tenant(conn: Conn, tenant_id: str) -> None:
    """For a pooled connection already inside a transaction: SET LOCAL app.tenant_id.
    The setting vanishes at commit/rollback, so the next borrower starts with no tenant."""
    if not tenant_id.strip():
        raise Unauthenticated("invalid tenant")
    await conn.execute(SET_TENANT, (tenant_id,))


@lru_cache
def get_user_store() -> InMemoryUserStore:
    return build_store(resolve_seed_password(app_env=get_settings().app_env))
