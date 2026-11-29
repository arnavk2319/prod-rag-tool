"""`registry_pointers` reads and writes plus the prompt gate check (ADR-0009). Postgres only."""

import math
from typing import Any, LiteralString

import psycopg

from rag_platform.adapters import sql_audit

Conn = psycopg.AsyncConnection[dict[str, Any]]

_LIST: LiteralString = "SELECT name, prompt_version FROM registry_pointers ORDER BY name"
_GET: LiteralString = "SELECT prompt_version FROM registry_pointers WHERE name = %s FOR UPDATE"
_GATE: LiteralString = "SELECT passed, metrics FROM gate_runs WHERE kind = %s"
_UPSERT: LiteralString = (
    "INSERT INTO registry_pointers (name, prompt_version, canary_percent, updated_at) "
    "VALUES (%s, %s, 0, now()) ON CONFLICT (name) DO UPDATE SET "
    "prompt_version = EXCLUDED.prompt_version, canary_percent = 0, updated_at = now()"
)


def gate_kind(name: str, version: str) -> str:
    """The gate_runs.kind that binds a passing gate run to one prompt version (no schema change)."""
    return f"prompt:{name}@{version}"


def metrics_clean(metrics: Any) -> bool:
    """A non-empty dict whose values are all finite, non-bool numbers (same rule as SqlEvalRuns)."""
    if not isinstance(metrics, dict) or not metrics:
        return False
    return all(
        isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)
        for v in metrics.values()
    )


async def list_pointers(conn: Conn) -> dict[str, str]:
    rows = await (await conn.execute(_LIST)).fetchall()
    return {r["name"]: r["prompt_version"] for r in rows if r["prompt_version"] is not None}


async def has_passing_gate(conn: Conn, name: str, version: str) -> bool:
    rows = await (await conn.execute(_GATE, (gate_kind(name, version),))).fetchall()
    return any(r["passed"] is True and metrics_clean(r["metrics"]) for r in rows)


async def set_pointer(
    conn: Conn, *, name: str, version: str, tenant_id: str, actor: str
) -> str | None:
    """Upsert the pointer and append the audit row on the caller's transaction.

    Returns the previous version (None when new). Caller has already checked the gate.
    """
    row = await (await conn.execute(_GET, (name,))).fetchone()
    old = row["prompt_version"] if row else None
    await conn.execute(_UPSERT, (name, version))
    await sql_audit.append(
        conn,
        tenant_id=tenant_id,
        actor=actor,
        action="admin.registry.pointer_set",
        target=name,
        detail={"name": name, "old": old, "new": version},
    )
    return old
