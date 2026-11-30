"""Postgres audit trail: append through `audit_append`, read, and verify the hash chain.

Append is the SECURITY DEFINER function from migration 0004 (one advisory lock, SHA-256 chain);
`rag_app` has no INSERT on the table. A tenant session lists only its own rows (RLS). The chain
spans all tenants, so `verify_chain` needs the owner connection (`DATABASE_ADMIN_URL`) and
recomputes every hash inside Postgres with the same expression the function uses.
"""

import base64
import binascii
from datetime import UTC, datetime
from typing import Any, LiteralString

import psycopg
from psycopg.types.json import Jsonb

from rag_platform.adapters._pg import tx
from rag_platform.domain.errors import ValidationFailed
from rag_platform.domain.ports import AuditEvent
from rag_platform.services.audit_detail import safe_detail

Conn = psycopg.AsyncConnection[dict[str, Any]]

_APPEND: LiteralString = "SELECT audit_append(%s, %s, %s, %s, %s, %s) AS id"
_LIST: LiteralString = (
    "SELECT audit_id, at, actor, action, coalesce(target, '') AS target, hash, detail "
    "FROM audit_log "
    "WHERE (%s::bigint IS NULL OR audit_id < %s::bigint) ORDER BY audit_id DESC LIMIT %s"
)
# Recomputes each row's hash from its predecessor with the audit_append formula. A row is bad
# when its stored prev_hash is not the previous row's hash, or its hash does not recompute.
_VERIFY: LiteralString = """
WITH chain AS (
    SELECT audit_id, prev_hash, hash, lag(hash) OVER (ORDER BY audit_id) AS expected_prev,
           sha256(coalesce(lag(hash) OVER (ORDER BY audit_id), ''::bytea) || convert_to(
               jsonb_build_array(
                   to_char(at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
                   tenant_id, actor, action, target, detail)::text, 'UTF8')) AS expected_hash
    FROM audit_log)
SELECT (SELECT count(*) FROM chain) AS checked,
       (SELECT min(audit_id) FROM chain
         WHERE prev_hash IS DISTINCT FROM expected_prev OR hash IS DISTINCT FROM expected_hash)
       AS first_bad
"""


def encode_cursor(audit_id: int) -> str:
    return base64.urlsafe_b64encode(str(audit_id).encode()).decode()


def decode_cursor(cursor: str | None) -> int | None:
    if cursor is None:
        return None
    try:
        return int(base64.urlsafe_b64decode(cursor.encode()).decode())
    except (ValueError, binascii.Error) as exc:
        raise ValidationFailed("invalid cursor") from exc


async def append(
    conn: Conn,
    *,
    tenant_id: str,
    actor: str,
    action: str,
    target: str | None,
    detail: dict[str, Any],
    at: datetime | None = None,
) -> int:
    """Append one row on the caller's transaction (so it commits or rolls back with the change).

    `tenant_id` must equal the session's `app.tenant_id` (the function refuses otherwise).
    """
    cur = await conn.execute(
        _APPEND,
        (at or datetime.now(UTC), tenant_id, actor, action, target, Jsonb(safe_detail(detail))),
    )
    row = await cur.fetchone()
    return int(row["id"]) if row else 0


async def list_page(
    conn: Conn, *, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    after = decode_cursor(cursor)
    cur = await conn.execute(_LIST, (after, after, limit + 1))
    rows = await cur.fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (encode_cursor(rows[-1]["audit_id"]) if more and rows else None)


async def verify_chain(admin_dsn: str) -> tuple[int, int | None]:
    """(rows checked, audit_id of the first bad row or None). Owner connection, read only."""
    async with tx(admin_dsn, role=None) as c:
        row = await (await c.execute(_VERIFY)).fetchone()
    if row is None:
        return 0, None
    return int(row["checked"]), (int(row["first_bad"]) if row["first_bad"] is not None else None)


class SqlAuditLog:
    """`AuditLog` port over `audit_append`, each record in its own tenant transaction."""

    def __init__(self, dsn: str, *, role: str | None = "rag_app") -> None:
        self._dsn = dsn
        self._role = role

    async def record(self, event: AuditEvent) -> None:
        async with tx(self._dsn, role=self._role, tenant_id=event.tenant_id or "system") as c:
            await append(
                c, tenant_id=event.tenant_id or "system", actor=event.actor, action=event.action,
                target=None, detail=event.detail, at=event.at,
            )  # fmt: skip

    async def list_events(self, tenant_id: str) -> list[AuditEvent]:
        async with tx(self._dsn, role=self._role, tenant_id=tenant_id) as c:
            cur = await c.execute(
                "SELECT at, actor, action, tenant_id, detail FROM audit_log ORDER BY audit_id"
            )
            return [
                AuditEvent(r["at"], r["actor"], r["action"], r["tenant_id"], r["detail"])
                for r in await cur.fetchall()
            ]
