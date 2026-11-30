"""Admin reads and writes for quarantined uploads (`quarantine_items`, ADR-0008, ADR-0011).

Every function takes the connection from `api.security.tenant_session` (role rag_app, tenant GUC
set) and filters by tenant explicitly; RLS is the backstop. A miss returns None and the route
answers one 404, so another tenant's id and an unknown id are indistinguishable. Statements are
module constants with bound parameters. Raw content is read only to re-run the safety check and
is never logged or returned.
"""

from typing import Any

import psycopg

Conn = psycopg.AsyncConnection[dict[str, Any]]
Row = dict[str, Any]

# FOR UPDATE: two concurrent releases or deletes of one item serialise, the second sees no row.
_GET_PENDING = (
    "SELECT q.item_id, q.job_id, q.raw_sha256, q.reason, q.created_at, j.acl_labels, j.status "
    "AS job_status FROM quarantine_items q LEFT JOIN ingest_jobs j "
    "ON j.tenant_id = q.tenant_id AND j.job_id = q.job_id "
    "WHERE q.tenant_id = %s AND q.item_id = %s AND q.status = 'pending' FOR UPDATE OF q"
)
_RAW = "SELECT content FROM raw_objects WHERE tenant_id = %s AND sha256 = %s"
_RESOLVE = (
    "UPDATE quarantine_items SET status = %s, resolved_at = now() "
    "WHERE tenant_id = %s AND item_id = %s AND status = 'pending'"
)
_REOPEN = (
    "UPDATE quarantine_items SET status = 'pending', resolved_at = NULL "
    "WHERE tenant_id = %s AND item_id = %s AND status = 'released'"
)
_RAW_STATUS = "UPDATE raw_objects SET status = %s WHERE tenant_id = %s AND sha256 = %s"
_JOB_QUEUE = (
    "UPDATE ingest_jobs SET status = 'queued', error = NULL, updated_at = now() "
    "WHERE tenant_id = %s AND job_id = %s AND status = 'quarantined'"
)
_JOB_REQUARANTINE = (
    "UPDATE ingest_jobs SET status = 'quarantined', error = %s, updated_at = now() "
    "WHERE tenant_id = %s AND job_id = %s AND status = 'queued'"
)
_JOB_REJECT = (
    "UPDATE ingest_jobs SET status = 'rejected', error = 'deleted_by_admin', updated_at = now() "
    "WHERE tenant_id = %s AND job_id = %s AND status = 'quarantined'"
)
_DELETE_ITEM = "DELETE FROM quarantine_items WHERE tenant_id = %s AND item_id = %s"
# The raw row is keyed (tenant, sha256) and the job id is derived from the same pair, so one job
# owns it. The guard still refuses to drop bytes another live job or an active document uses.
_DELETE_RAW = (
    "DELETE FROM raw_objects r WHERE r.tenant_id = %(t)s AND r.sha256 = %(sha)s "
    "AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.tenant_id = r.tenant_id "
    "AND d.doc_hash = r.sha256 AND d.status = 'active') "
    "AND NOT EXISTS (SELECT 1 FROM ingest_jobs j WHERE j.tenant_id = r.tenant_id "
    "AND j.raw_sha256 = r.sha256 AND j.job_id <> %(job)s AND j.status IN ('queued', 'running'))"
)


async def get_pending(conn: Conn, tenant_id: str, item_id: str) -> Row | None:
    cur = await conn.execute(_GET_PENDING, (tenant_id, item_id))
    return await cur.fetchone()


async def raw_content(conn: Conn, tenant_id: str, sha256: str) -> bytes | None:
    row = await (await conn.execute(_RAW, (tenant_id, sha256))).fetchone()
    return bytes(row["content"]) if row else None


async def mark_released(conn: Conn, tenant_id: str, item: Row) -> bool:
    """Item released, raw object back to `raw`, job queued again; all in the caller's tx."""
    cur = await conn.execute(_RESOLVE, ("released", tenant_id, item["item_id"]))
    if cur.rowcount != 1:
        return False
    await conn.execute(_RAW_STATUS, ("raw", tenant_id, item["raw_sha256"]))
    await conn.execute(_JOB_QUEUE, (tenant_id, item["job_id"]))
    return True


async def revert_release(conn: Conn, tenant_id: str, item: Row) -> bool:
    """Undo `mark_released` when the job could not be handed to the queue.

    Only while the job is still `queued`: if a worker already took the message (the publish
    succeeded although the caller saw a failure) nothing is touched and False is returned."""
    cur = await conn.execute(_JOB_REQUARANTINE, (item["reason"], tenant_id, item["job_id"]))
    if cur.rowcount != 1:
        return False
    await conn.execute(_REOPEN, (tenant_id, item["item_id"]))
    await conn.execute(_RAW_STATUS, ("quarantined", tenant_id, item["raw_sha256"]))
    return True


async def delete_item(conn: Conn, tenant_id: str, item: Row) -> None:
    """Remove the item and its raw bytes. The job is kept as `rejected` (a trace, and a later
    re-upload of the same bytes starts a fresh run instead of hitting a dead quarantined job)."""
    await conn.execute(_DELETE_ITEM, (tenant_id, item["item_id"]))
    await conn.execute(
        _DELETE_RAW, {"t": tenant_id, "sha": item["raw_sha256"], "job": item["job_id"]}
    )
    await conn.execute(_JOB_REJECT, (tenant_id, item["job_id"]))
