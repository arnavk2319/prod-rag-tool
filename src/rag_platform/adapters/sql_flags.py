"""Control flags in Postgres (the only home of the kill switch; never env or cache)."""

from typing import Any, LiteralString

import psycopg
from psycopg.types.json import Jsonb

Conn = psycopg.AsyncConnection[dict[str, Any]]

GENERATION_ENABLED = "generation_enabled"
KNOWN_FLAGS: dict[str, bool | int | str] = {GENERATION_ENABLED: True}  # key -> default

_GET: LiteralString = "SELECT value FROM control_flags WHERE flag = %s"
_PUT: LiteralString = (
    "INSERT INTO control_flags (flag, value, updated_by, updated_at) VALUES (%s, %s, %s, now()) "
    "ON CONFLICT (flag) DO UPDATE SET value = EXCLUDED.value, "
    "updated_by = EXCLUDED.updated_by, updated_at = now() RETURNING value"
)


async def get_flag(conn: Conn, key: str) -> bool | int | str:
    row = await (await conn.execute(_GET, (key,))).fetchone()
    return row["value"] if row else KNOWN_FLAGS[key]


async def put_flag(conn: Conn, key: str, value: bool | int | str, actor: str) -> bool | int | str:
    row = await (await conn.execute(_PUT, (key, Jsonb(value), actor))).fetchone()
    return row["value"] if row else value


async def generation_enabled(conn: Conn) -> bool:
    """Read by the chat path on every request; a missing row means enabled."""
    return bool(await get_flag(conn, GENERATION_ENABLED))
