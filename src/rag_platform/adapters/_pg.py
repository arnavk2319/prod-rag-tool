"""Shared psycopg helper: one transaction per call, role and tenant set per transaction."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from rag_platform.domain.errors import ValidationFailed

SET_TENANT = "SELECT set_config('app.tenant_id', %s, true)"


def normalize_dsn(dsn: str) -> str:
    return dsn.replace("postgresql+psycopg://", "postgresql://")


@asynccontextmanager
async def tx(
    dsn: str, *, role: str | None = "rag_app", tenant_id: str | None = None
) -> AsyncIterator[psycopg.AsyncConnection[dict[str, Any]]]:
    """Commits on success, rolls back on any exception. `role` is configuration, never input.

    `tenant_id=None` sets no tenant (RLS then shows nothing); an empty or blank tenant id is
    rejected with ValidationFailed because '' is not a tenant and must never reach the GUC.
    """
    if tenant_id is not None and not tenant_id.strip():
        raise ValidationFailed("tenant_id must not be empty")
    async with await psycopg.AsyncConnection.connect(
        normalize_dsn(dsn), row_factory=dict_row
    ) as conn:
        if role:
            # role is configuration, never input, and is quoted with sql.Identifier
            # nosemgrep: sqlalchemy-execute-raw-query
            await conn.execute(sql.SQL("SET ROLE {}").format(sql.Identifier(role)))
        if tenant_id is not None:
            await conn.execute(SET_TENANT, (tenant_id,))
        yield conn
