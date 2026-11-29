"""Owner-scoped reads and writes for chats, messages, traces and documents.

Every function takes a connection from `api.security.tenant_session` (role rag_app, tenant GUC
set, RLS on) and still filters by tenant and owner explicitly: RLS is the backstop, not the
only check. A miss returns None; the route turns it into 404 so existence is never revealed.
"""

import re
import uuid
from typing import Any

import psycopg

from rag_platform.services.generation.trace import clean_trace_id, row_key

Conn = psycopg.AsyncConnection[dict[str, Any]]
Row = dict[str, Any]
_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


async def create_session(conn: Conn, tenant_id: str, user_id: str) -> Row:
    cur = await conn.execute(
        "INSERT INTO chat_sessions (session_id, tenant_id, user_id) VALUES (%s, %s, %s) "
        "RETURNING session_id, created_at",
        (f"c-{uuid.uuid4().hex}", tenant_id, user_id),
    )
    return await _one(cur)


async def list_sessions(conn: Conn, tenant_id: str, user_id: str, limit: int) -> list[Row]:
    cur = await conn.execute(
        "SELECT session_id, created_at FROM chat_sessions WHERE tenant_id = %s AND user_id = %s "
        "ORDER BY created_at DESC, session_id LIMIT %s",
        (tenant_id, user_id, limit),
    )
    return list(await cur.fetchall())


async def get_session(conn: Conn, tenant_id: str, user_id: str, session_id: str) -> Row | None:
    cur = await conn.execute(
        "SELECT session_id, created_at FROM chat_sessions "
        "WHERE session_id = %s AND tenant_id = %s AND user_id = %s",
        (session_id, tenant_id, user_id),
    )
    return await cur.fetchone()


# The stored key is tenant-scoped (`row_key`); callers see the id they supplied (`llm.trace_id`),
# falling back to the stored key for rows written before that (the computed column wins).
_TRACE_COLS = "t.*, coalesce(t.llm->>'trace_id', t.trace_id) AS trace_id"


async def get_message_trace(
    conn: Conn, tenant_id: str, user_id: str, session_id: str, message_id: str
) -> Row | None:
    """The trace of one message, only if the message sits in a session the user owns."""
    cur = await conn.execute(
        f"SELECT {_TRACE_COLS} FROM request_traces t "  # noqa: S608
        "JOIN chat_messages m ON m.message_id = t.message_id AND m.tenant_id = t.tenant_id "
        "JOIN chat_sessions s ON s.session_id = m.session_id AND s.tenant_id = m.tenant_id "
        "WHERE t.tenant_id = %s AND s.user_id = %s AND s.session_id = %s AND m.message_id = %s",
        (tenant_id, user_id, session_id, message_id),
    )
    return await cur.fetchone()


async def get_trace(conn: Conn, tenant_id: str, trace_id: str) -> Row | None:
    """By the caller-visible id; an id that could never have been stored matches nothing new."""
    if not _ID.fullmatch(trace_id):
        return None
    cur = await conn.execute(
        f"SELECT {_TRACE_COLS} FROM request_traces t "  # noqa: S608
        "WHERE t.tenant_id = %s AND (t.trace_id = %s "
        "OR (t.trace_id = %s AND t.llm->>'trace_id' IS NULL))",
        (tenant_id, row_key(tenant_id, clean_trace_id(trace_id)), trace_id),
    )
    return await cur.fetchone()


async def list_traces(conn: Conn, tenant_id: str, limit: int) -> list[Row]:
    cur = await conn.execute(
        f"SELECT {_TRACE_COLS} FROM request_traces t WHERE t.tenant_id = %s "  # noqa: S608
        "ORDER BY t.at DESC, t.trace_id LIMIT %s",
        (tenant_id, limit),
    )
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
