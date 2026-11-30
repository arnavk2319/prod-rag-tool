"""Owner-scoped reads and writes for chats, messages, traces and documents.

Every function takes a connection from `api.security.tenant_session` (role rag_app, tenant GUC
set, RLS on) and still filters by tenant and owner explicitly: RLS is the backstop, not the
only check. A miss returns None; the route turns it into 404 so existence is never revealed.
"""

import re
import uuid
from datetime import datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from rag_platform.chat_pii_settings import get_chat_pii_settings
from rag_platform.services.chat_pii import redact_for_store
from rag_platform.services.generation.trace import clean_trace_id, row_key

Conn = psycopg.AsyncConnection[dict[str, Any]]
Row = dict[str, Any]
_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


async def create_session(conn: Conn, tenant_id: str, user_id: str, title: str | None = None) -> Row:
    cur = await conn.execute(
        "INSERT INTO chat_sessions (session_id, tenant_id, user_id, title) "
        "VALUES (%s, %s, %s, %s) RETURNING session_id, created_at, title",
        (f"c-{uuid.uuid4().hex}", tenant_id, user_id, title),
    )
    return await _one(cur)


async def list_sessions(conn: Conn, tenant_id: str, user_id: str, limit: int) -> list[Row]:
    cur = await conn.execute(
        "SELECT session_id, created_at, title FROM chat_sessions "
        "WHERE tenant_id = %s AND user_id = %s "
        "ORDER BY created_at DESC, session_id LIMIT %s",
        (tenant_id, user_id, limit),
    )
    return list(await cur.fetchall())


async def get_session(conn: Conn, tenant_id: str, user_id: str, session_id: str) -> Row | None:
    cur = await conn.execute(
        "SELECT session_id, created_at, title FROM chat_sessions "
        "WHERE session_id = %s AND tenant_id = %s AND user_id = %s",
        (session_id, tenant_id, user_id),
    )
    return await cur.fetchone()


async def rename_session(
    conn: Conn, tenant_id: str, user_id: str, session_id: str, title: str
) -> Row | None:
    """Set the caller's own chat title (already validated); None when not theirs or missing."""
    cur = await conn.execute(
        "UPDATE chat_sessions SET title = %s WHERE session_id = %s AND tenant_id = %s "
        "AND user_id = %s RETURNING session_id, created_at, title",
        (title, session_id, tenant_id, user_id),
    )
    return await cur.fetchone()


async def delete_session(conn: Conn, tenant_id: str, user_id: str, session_id: str) -> bool:
    """Delete the caller's own chat; its messages go with it (FK cascade). Traces are kept."""
    cur = await conn.execute(
        "DELETE FROM chat_sessions WHERE session_id = %s AND tenant_id = %s AND user_id = %s",
        (session_id, tenant_id, user_id),
    )
    return cur.rowcount == 1


# The stored key is tenant-scoped (`row_key`); callers see the id they supplied (`llm.trace_id`),
# falling back to the stored key for rows written before that (the computed column wins).
_TRACE_COLS = "t.*, t.trace_id AS row_key, coalesce(t.llm->>'trace_id', t.trace_id) AS trace_id"
# A trace belongs to a user through its message's session (request_traces has no user column);
# `%(owner)s` NULL means tenant-wide (admin or auditor), otherwise only that user's traces.
_OWNED = (
    "(%(owner)s::text IS NULL OR EXISTS (SELECT 1 FROM chat_messages m "
    "JOIN chat_sessions s ON s.session_id = m.session_id AND s.tenant_id = m.tenant_id "
    "WHERE m.message_id = t.message_id AND m.tenant_id = t.tenant_id AND s.user_id = %(owner)s))"
)
_GET_MESSAGE_TRACE = (
    f"SELECT {_TRACE_COLS} FROM request_traces t "  # noqa: S608
    "JOIN chat_messages m ON m.message_id = t.message_id AND m.tenant_id = t.tenant_id "
    "JOIN chat_sessions s ON s.session_id = m.session_id AND s.tenant_id = m.tenant_id "
    "WHERE t.tenant_id = %(t)s AND s.session_id = %(sid)s AND m.message_id = %(mid)s "
    "AND (%(owner)s::text IS NULL OR s.user_id = %(owner)s)"
)
_GET_TRACE = (
    f"SELECT {_TRACE_COLS} FROM request_traces t "  # noqa: S608
    "WHERE t.tenant_id = %(t)s AND (t.trace_id = %(key)s "
    "OR (t.trace_id = %(raw)s AND t.llm->>'trace_id' IS NULL)) AND " + _OWNED
)
_LIST_TRACES = (
    f"SELECT {_TRACE_COLS} FROM request_traces t WHERE t.tenant_id = %(t)s AND " + _OWNED + " "  # noqa: S608
    "AND (%(after_at)s::timestamptz IS NULL OR (t.at, t.trace_id) < (%(after_at)s, %(after_key)s)) "
    "ORDER BY t.at DESC, t.trace_id DESC LIMIT %(limit)s"
)


async def get_message_trace(
    conn: Conn,
    tenant_id: str,
    user_id: str,
    session_id: str,
    message_id: str,
    *,
    admin: bool = False,
) -> Row | None:
    """The trace of one message: the session owner's, or any in the tenant for an admin."""
    cur = await conn.execute(
        _GET_MESSAGE_TRACE,
        {"t": tenant_id, "sid": session_id, "mid": message_id, "owner": None if admin else user_id},
    )
    return await cur.fetchone()


async def get_trace(
    conn: Conn, tenant_id: str, trace_id: str, owner: str | None = None
) -> Row | None:
    """By the caller-visible id; `owner` limits it to that user's own traces (None: whole tenant).
    An id that could never have been stored matches nothing."""
    if not _ID.fullmatch(trace_id):
        return None
    # constant statement, every value is a bound parameter
    # nosemgrep: sqlalchemy-execute-raw-query
    cur = await conn.execute(
        _GET_TRACE,
        {"t": tenant_id, "key": row_key(tenant_id, clean_trace_id(trace_id)), "raw": trace_id,
         "owner": owner},
    )  # fmt: skip
    return await cur.fetchone()


async def list_traces(
    conn: Conn,
    tenant_id: str,
    limit: int,
    owner: str | None = None,
    after: tuple[datetime, str] | None = None,
) -> list[Row]:
    """Newest first; `after` is the (at, stored key) of the last row of the previous page."""
    # constant statement, every value is a bound parameter
    # nosemgrep: sqlalchemy-execute-raw-query
    cur = await conn.execute(
        _LIST_TRACES,
        {"t": tenant_id, "owner": owner, "limit": limit,
         "after_at": after[0] if after else None, "after_key": after[1] if after else None},
    )  # fmt: skip
    return list(await cur.fetchall())


_READABLE_CHUNKS = (
    "SELECT chunk_id, doc_id FROM chunks WHERE tenant_id = %s AND index_version = %s "
    "AND chunk_id = ANY(%s) AND acl_labels <@ %s::text[] AND cardinality(acl_labels) > 0 "
    "AND NOT EXISTS (SELECT 1 FROM documents d WHERE d.tenant_id = chunks.tenant_id "
    "AND d.doc_id = chunks.doc_id AND d.status = 'retired')"  # retired: ids hidden too
)


async def readable_chunk_docs(
    conn: Conn, tenant_id: str, labels: list[str], index_version: str, chunk_ids: list[str]
) -> dict[str, str]:
    """chunk id -> document id for the chunks the caller may read (others are left out)."""
    if not chunk_ids:
        return {}
    cur = await conn.execute(_READABLE_CHUNKS, (tenant_id, index_version, chunk_ids, labels))
    return {r["chunk_id"]: r["doc_id"] for r in await cur.fetchall()}


# One chunk of the live index for the source pane. The tenant, the chunk ACL, the ACL of the
# document's latest version and the retired status are all checked in this statement; a miss is
# a 404 either way.
_GET_CHUNK = (
    "SELECT c.chunk_id, c.doc_id, c.parent_id, c.text, c.span_start, c.span_end, c.page, "
    "c.section, p.heading_path, d.title "
    "FROM index_alias a "
    "JOIN chunks c ON c.index_version = a.index_version AND c.tenant_id = %(t)s "
    "AND c.doc_id = %(doc)s AND c.chunk_id = %(chunk)s "
    "LEFT JOIN parent_chunks p ON p.index_version = c.index_version AND p.tenant_id = c.tenant_id "
    "AND p.parent_id = c.parent_id "
    "JOIN (SELECT DISTINCT ON (doc_id) doc_id, title, acl_labels FROM documents "
    "WHERE tenant_id = %(t)s AND doc_id = %(doc)s ORDER BY doc_id, version DESC) d "
    "ON d.doc_id = c.doc_id "
    "WHERE a.alias = 'live' AND c.acl_labels <@ %(labels)s::text[] "
    "AND cardinality(c.acl_labels) > 0 "
    "AND d.acl_labels <@ %(labels)s::text[] AND cardinality(d.acl_labels) > 0 "
    "AND NOT EXISTS (SELECT 1 FROM documents r WHERE r.tenant_id = c.tenant_id "
    "AND r.doc_id = c.doc_id AND r.status = 'retired')"  # a retired document is a 404
)


async def get_chunk(
    conn: Conn, tenant_id: str, labels: list[str], doc_id: str, chunk_id: str
) -> Row | None:
    cur = await conn.execute(
        _GET_CHUNK, {"t": tenant_id, "labels": labels, "doc": doc_id, "chunk": chunk_id}
    )
    return await cur.fetchone()


async def insert_message(
    conn: Conn,
    tenant_id: str,
    session_id: str,
    message_id: str,
    role: str,
    content: str,
    citations: list[dict[str, Any]],
) -> None:
    """created_at is the statement clock, so a question and its answer in one transaction keep
    their order. PII is redacted here, the single write path (ADR-0013); citations hold ids and
    spans only."""
    if get_chat_pii_settings().chat_redact_before_store:
        content = redact_for_store(content)
    await conn.execute(
        "INSERT INTO chat_messages (message_id, session_id, tenant_id, role, content, citations, "
        "created_at) VALUES (%s, %s, %s, %s, %s, %s, clock_timestamp())",
        (message_id, session_id, tenant_id, role, content, Jsonb(citations)),
    )


_LIST_MESSAGES = (
    "SELECT * FROM (SELECT m.message_id, m.role, m.content, m.citations, m.created_at, "
    "t.outcome, t.cache, t.versions, t.llm, t.latency_ms, "
    "coalesce(t.llm->>'trace_id', t.trace_id) AS trace_id "
    "FROM chat_messages m LEFT JOIN request_traces t "
    "ON t.message_id = m.message_id AND t.tenant_id = m.tenant_id "
    "WHERE m.tenant_id = %s AND m.session_id = %s "
    "ORDER BY m.created_at DESC, m.message_id DESC LIMIT %s) newest "
    "ORDER BY created_at, message_id"
)


async def list_messages(
    conn: Conn, tenant_id: str, user_id: str, session_id: str, limit: int = 200
) -> list[Row]:
    """The newest `limit` messages of one chat, oldest first, each answer with its trace. Empty
    unless the session belongs to the caller (callers 404 on a missing session first)."""
    if await get_session(conn, tenant_id, user_id, session_id) is None:
        return []
    cur = await conn.execute(_LIST_MESSAGES, (tenant_id, session_id, limit))
    return list(await cur.fetchall())


_DOC_COLS = "doc_id, title, status, acl_labels, effective_date, created_at"
# Spec ACL rule: readable when acl_labels is a non-empty subset of the user's labels.
_ACL = "acl_labels <@ %s::text[] AND cardinality(acl_labels) > 0"


async def get_document(conn: Conn, tenant_id: str, labels: list[str], doc_id: str) -> Row | None:
    """Latest version first, then the ACL: a tightened newer version is never bypassed."""
    cur = await conn.execute(
        f"SELECT * FROM (SELECT {_DOC_COLS} FROM documents WHERE tenant_id = %s AND doc_id = %s "  # noqa: S608
        f"ORDER BY version DESC LIMIT 1) latest WHERE {_ACL}",
        (tenant_id, doc_id, labels),
    )
    return await cur.fetchone()


async def list_documents(conn: Conn, tenant_id: str, labels: list[str], limit: int) -> list[Row]:
    cur = await conn.execute(
        f"SELECT * FROM (SELECT DISTINCT ON (doc_id) {_DOC_COLS} FROM documents "  # noqa: S608
        "WHERE tenant_id = %s ORDER BY doc_id, version DESC) latest "
        f"WHERE {_ACL} ORDER BY doc_id LIMIT %s",
        (tenant_id, labels, limit),
    )
    return list(await cur.fetchall())


async def _one(cur: Any) -> Row:
    row = await cur.fetchone()
    assert row is not None  # noqa: S101 (RETURNING always yields a row)
    return dict(row)
