"""Read model for the admin version list and detail: version, gate run and policy summary."""

import base64
import binascii
from datetime import datetime
from typing import Any, LiteralString

import psycopg

from rag_platform.domain.errors import ValidationFailed

Conn = psycopg.AsyncConnection[dict[str, Any]]

_SELECT: LiteralString = (
    "SELECT v.index_version, v.status, v.parent_version, v.created_at, g.passed, g.metrics, "
    "p.change_kind, p.change_reason, p.embedder_id, p.chunker_version AS policy_chunker, "
    "p.status AS policy_status, p.policy_hash, p.mlflow_synced "
    "FROM index_versions v LEFT JOIN gate_runs g ON g.gate_run_id = v.gate_run_id "
    "LEFT JOIN pipeline_policies p ON p.policy_id = v.policy_id "
)
_PAGE: LiteralString = (
    _SELECT + "WHERE (%s::timestamptz IS NULL OR (v.created_at, v.index_version) < (%s, %s)) "
    "ORDER BY v.created_at DESC, v.index_version DESC LIMIT %s"
)
_ONE: LiteralString = _SELECT + "WHERE v.index_version = %s"


def _cursor(row: dict[str, Any]) -> str:
    raw = f"{row['created_at'].isoformat()}|{row['index_version']}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def _decode(cursor: str | None) -> tuple[datetime | None, str | None]:
    if cursor is None:
        return None, None
    try:
        ts, _, version = base64.urlsafe_b64decode(cursor.encode()).decode().partition("|")
        return datetime.fromisoformat(ts), version
    except (ValueError, binascii.Error) as exc:
        raise ValidationFailed("invalid cursor") from exc


async def list_versions(
    conn: Conn, *, limit: int, cursor: str | None
) -> tuple[list[dict[str, Any]], str | None]:
    ts, version = _decode(cursor)
    # module-level constant SQL, values bound as parameters (no interpolation)
    # nosemgrep: sqlalchemy-execute-raw-query
    cur = await conn.execute(_PAGE, (ts, ts, version, limit + 1))
    rows = await cur.fetchall()
    more = len(rows) > limit
    rows = rows[:limit]
    return rows, (_cursor(rows[-1]) if more and rows else None)


async def get_version(conn: Conn, index_version: str) -> dict[str, Any] | None:
    # module-level constant SQL, value bound as a parameter (no interpolation)
    # nosemgrep: sqlalchemy-execute-raw-query
    cur = await conn.execute(_ONE, (index_version,))
    return await cur.fetchone()


async def live_parent(conn: Conn) -> str | None:
    """parent_version of the version the live alias points at (the rollback target)."""
    row = await (
        await conn.execute(
            "SELECT v.parent_version FROM index_alias a "
            "JOIN index_versions v ON v.index_version = a.index_version WHERE a.alias = 'live'"
        )
    ).fetchone()
    return row["parent_version"] if row else None


async def live_version(conn: Conn) -> str | None:
    """The index version the live alias points at (part of the answer-cache key)."""
    row = await (
        await conn.execute("SELECT index_version FROM index_alias WHERE alias = 'live'")
    ).fetchone()
    return row["index_version"] if row else None
