"""Postgres `request_traces` writer: one row per request, inside the tenant's RLS context.

`rag_app` has INSERT and SELECT only (no update, no delete) and the tenant policy has a
WITH CHECK, so a row for another tenant than the session's is refused by Postgres. The stored key
is `row_key(tenant, trace_id)` (tenant-scoped; the caller-visible id is kept in `llm.trace_id`),
so no tenant can claim another's id. A repeat raises TraceConflict. Every column is an id, number,
version string or enum (ADR-0003).
"""

from typing import LiteralString

from psycopg.types.json import Jsonb

from rag_platform.adapters._pg import tx
from rag_platform.services.generation.trace import TraceConflict, TraceRecord, row_key

_INSERT: LiteralString = (
    "INSERT INTO request_traces (trace_id, message_id, tenant_id, outcome, cache, versions, "
    "retrieval, llm, tokens, latency_ms) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) "
    "ON CONFLICT (trace_id) DO NOTHING RETURNING trace_id"
)


class SqlTraceWriter:
    """`TraceWriter` port over Postgres; each record is its own tenant transaction."""

    def __init__(self, dsn: str, *, role: str | None = "rag_app") -> None:
        self._dsn = dsn
        self._role = role

    async def write(self, record: TraceRecord) -> None:
        async with tx(self._dsn, role=self._role, tenant_id=record.tenant_id) as c:
            cur = await c.execute(
                _INSERT,
                (
                    row_key(record.tenant_id, record.trace_id), record.message_id,
                    record.tenant_id, record.outcome,
                    record.cache, Jsonb(record.versions), Jsonb(record.retrieval),
                    Jsonb({**record.llm, "trace_id": record.trace_id}), Jsonb(record.tokens),
                    Jsonb(record.latency_ms),
                ),
            )  # fmt: skip
            if await cur.fetchone() is None:
                raise TraceConflict(record.trace_id)
