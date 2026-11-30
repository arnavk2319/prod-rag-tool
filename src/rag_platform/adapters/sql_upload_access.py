# ruff: noqa: S608
"""Tenant-scoped reads and writes for the upload API: job ownership, document/job views,
idempotency keys and the quarantine list (ADR-0008).

Every function takes the connection from `api.security.tenant_session` (role rag_app, tenant GUC
set) and still filters by tenant explicitly; RLS is the backstop. A miss returns None and the
route answers 404, so another tenant's or another user's document is never revealed.
"""

from typing import Any

import psycopg

Conn = psycopg.AsyncConnection[dict[str, Any]]
Row = dict[str, Any]

_SHA_DOC = "'doc-' || left(j.raw_sha256, 16)"
# job status -> document status (api DocumentStatus values)
_JOB_DOC_STATUS = (
    "CASE j.status WHEN 'queued' THEN 'received' WHEN 'running' THEN 'parsing' "
    "WHEN 'done' THEN 'live' WHEN 'quarantined' THEN 'quarantined' ELSE 'failed' END"
)
# `live` only when the live index version holds the document; an active document whose version is
# staged but not committed (or whose commit failed) reports `indexing`, never `live`.
_DOC_STATUS = (
    "CASE WHEN d.status <> 'active' THEN 'failed' WHEN EXISTS (SELECT 1 FROM index_alias a "
    "JOIN parent_chunks pc ON pc.index_version = a.index_version AND pc.tenant_id = d.tenant_id "
    "AND pc.doc_id = d.doc_id WHERE a.alias = 'live') THEN 'live' "
    "WHEN EXISTS (SELECT 1 FROM ingest_jobs fj WHERE fj.tenant_id = d.tenant_id "
    "AND fj.raw_sha256 = d.doc_hash AND fj.status = 'failed') THEN 'failed' ELSE 'indexing' END"
)
# Readable live document: latest version, non-empty subset of the caller's labels.
_LIVE = (
    "SELECT d.doc_id, d.title, " + _DOC_STATUS + " AS status, d.acl_labels, d.effective_date, "
    "d.created_at, NULL::text AS reason FROM ("
    "SELECT DISTINCT ON (doc_id) * FROM documents WHERE tenant_id = %(t)s "
    "ORDER BY doc_id, version DESC) d "
    "WHERE d.status = 'active' AND d.acl_labels <@ %(labels)s::text[] "
    "AND cardinality(d.acl_labels) > 0"
)
# A document that is not live yet (or never will be): visible to its uploader or an admin only.
_PENDING = (
    "SELECT "
    + _SHA_DOC
    + " AS doc_id, COALESCE(j.title, j.job_id) AS title, "
    + _JOB_DOC_STATUS
    + " AS status, j.acl_labels, NULL::date AS effective_date, j.created_at, "
    "COALESCE(q.reason, j.error) AS reason "
    "FROM ingest_jobs j LEFT JOIN quarantine_items q "
    "ON q.tenant_id = j.tenant_id AND q.job_id = j.job_id "
    "WHERE j.tenant_id = %(t)s AND j.status <> 'done' AND (j.user_id = %(u)s OR %(admin)s) "
    "AND NOT EXISTS (SELECT 1 FROM documents x WHERE x.tenant_id = j.tenant_id "
    "AND x.doc_id = " + _SHA_DOC + ")"
)
_VISIBLE = f"({_LIVE} UNION ALL {_PENDING})"
# Full statements are built once from the constants above; every user value is a bound parameter.
_LIST_SQL = (
    f"SELECT * FROM {_VISIBLE} v WHERE (%(status)s::text IS NULL OR v.status = %(status)s) "
    "AND (%(after)s::text IS NULL OR v.doc_id > %(after)s) ORDER BY v.doc_id LIMIT %(limit)s"
)
_GET_DOC_SQL = f"SELECT * FROM {_VISIBLE} v WHERE v.doc_id = %(doc)s"
_RETIRE_SQL = (
    "UPDATE documents SET status = 'retired' WHERE tenant_id = %s AND doc_id = %s "
    "AND status = 'active' RETURNING doc_hash"
)
_ANY_RETIRED_SQL = (
    "SELECT 1 FROM documents WHERE tenant_id = %s AND doc_id = ANY(%s) "
    "AND status = 'retired' LIMIT 1"
)
_DROP_RAW_SQL = "DELETE FROM raw_objects WHERE tenant_id = %s AND sha256 = %s"
_GET_JOB_SQL = (
    "SELECT j.job_id, j.status, j.doc_id, j.created_at, j.updated_at, "
    "COALESCE(q.reason, j.error) AS reason, " + _SHA_DOC + " AS doc_key "
    "FROM ingest_jobs j LEFT JOIN quarantine_items q "
    "ON q.tenant_id = j.tenant_id AND q.job_id = j.job_id "
    "WHERE j.tenant_id = %s AND j.job_id = %s AND (j.user_id = %s OR %s)"
)


async def list_documents(
    conn: Conn,
    tenant_id: str,
    user_id: str,
    labels: list[str],
    *,
    admin: bool,
    status: str | None,
    after: str | None,
    limit: int,
) -> list[Row]:
    """Visible documents ordered by id; the status filter runs in the same scoped query."""
    cur = await conn.execute(
        _LIST_SQL,
        {
            "t": tenant_id, "u": user_id, "labels": labels, "admin": admin,
            "status": status, "after": after, "limit": limit,
        },
    )  # fmt: skip
    return list(await cur.fetchall())


async def get_document(
    conn: Conn, tenant_id: str, user_id: str, labels: list[str], *, admin: bool, doc_id: str
) -> Row | None:
    # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
    cur = await conn.execute(
        _GET_DOC_SQL,
        {"t": tenant_id, "u": user_id, "labels": labels, "admin": admin, "doc": doc_id},
    )
    return await cur.fetchone()


async def retire_document(conn: Conn, tenant_id: str, doc_id: str) -> int:
    """Mark every active version of the document `retired` and drop its raw object, on the
    caller's transaction (one commit for both, and the audit row). Returns rows retired.
    Retrieval hides the document at once (anti-join on `documents.status`); the raw bytes go
    here; indexed chunk text stays in retained index versions until retention drops them."""
    cur = await conn.execute(_RETIRE_SQL, (tenant_id, doc_id))
    rows = await cur.fetchall()
    for r in rows:
        await conn.execute(_DROP_RAW_SQL, (tenant_id, r["doc_hash"]))
    return len(rows)


async def any_retired(conn: Conn, tenant_id: str, doc_ids: list[str]) -> bool:
    """True when one of the documents is retired (a cached answer must not outlive its delete)."""
    if not doc_ids:
        return False
    cur = await conn.execute(_ANY_RETIRED_SQL, (tenant_id, doc_ids))
    return await cur.fetchone() is not None


async def get_job(
    conn: Conn, tenant_id: str, user_id: str, *, admin: bool, job_id: str
) -> Row | None:
    """A job is visible to its uploader or an admin of the same tenant."""
    # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
    cur = await conn.execute(
        _GET_JOB_SQL,
        (tenant_id, job_id, user_id, admin),
    )
    return await cur.fetchone()


async def claim_owner(
    conn: Conn, tenant_id: str, job_id: str, user_id: str, title: str, labels: list[str]
) -> None:
    """Record the uploader on a job the first time (a re-submit keeps the first owner)."""
    await conn.execute(
        "UPDATE ingest_jobs SET user_id = %s, title = %s, acl_labels = %s "
        "WHERE tenant_id = %s AND job_id = %s AND user_id IS NULL",
        (user_id, title, labels, tenant_id, job_id),
    )


async def get_idempotent(conn: Conn, tenant_id: str, user_id: str, key: str) -> Row | None:
    """The stored response for a key younger than 24 hours (older ones are purged first)."""
    await conn.execute(
        "DELETE FROM idempotency_keys WHERE tenant_id = %s AND user_id = %s AND idem_key = %s "
        "AND created_at < now() - interval '24 hours'",
        (tenant_id, user_id, key),
    )
    cur = await conn.execute(
        "SELECT fingerprint, job_id, doc_id FROM idempotency_keys "
        "WHERE tenant_id = %s AND user_id = %s AND idem_key = %s",
        (tenant_id, user_id, key),
    )
    return await cur.fetchone()


async def put_idempotent(
    conn: Conn, tenant_id: str, user_id: str, key: str, fingerprint: str, job_id: str, doc_id: str
) -> None:
    await conn.execute(
        "INSERT INTO idempotency_keys (tenant_id, user_id, idem_key, fingerprint, job_id, doc_id) "
        "VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING",
        (tenant_id, user_id, key, fingerprint, job_id, doc_id),
    )


async def list_quarantine(conn: Conn, tenant_id: str, limit: int, after: str | None) -> list[Row]:
    """Pending quarantine items of the tenant: reason and ids only, never raw content."""
    cur = await conn.execute(
        "SELECT q.item_id, q.reason, q.created_at, 'doc-' || left(q.raw_sha256, 16) AS doc_id "
        "FROM quarantine_items q WHERE q.tenant_id = %s AND q.status = 'pending' "
        "AND (%s::text IS NULL OR q.item_id > %s) ORDER BY q.item_id LIMIT %s",
        (tenant_id, after, after, limit),
    )
    return list(await cur.fetchall())
