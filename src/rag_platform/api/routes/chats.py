"""Chats, messages and per-message traces."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from rag_platform.adapters import sql_access
from rag_platform.api.routes._common import Cursor, Limit, not_implemented, spec
from rag_platform.api.schemas import (
    ActionResult,
    Chat,
    ChatCreate,
    ChatDetail,
    ChatPage,
    ChatUpdate,
    Message,
    MessageCreate,
    TraceDetail,
)
from rag_platform.api.security import TenantContext, tenant_session
from rag_platform.api.trace_mapping import trace_detail
from rag_platform.domain.errors import NotFound

router = APIRouter(prefix="/v1", tags=["chats"])
Ctx = Annotated[TenantContext, Depends(tenant_session)]


def _chat(row: dict[str, Any], title: str | None = None) -> Chat:
    # chat_sessions has no title or updated_at column yet (T-026); title is a fixed placeholder
    return Chat(
        id=row["session_id"],
        title=title or "New chat",
        created_at=row["created_at"],
        updated_at=row["created_at"],
    )


@router.post(
    "/chats",
    **spec("create_chat", Chat, summary="Create a chat", status=201, idempotent=True),
)
async def create_chat(body: ChatCreate, ctx: Ctx) -> Chat:
    p = ctx.principal
    row = await sql_access.create_session(ctx.conn, p.tenant_id, p.user_id)
    await ctx.conn.commit()
    return _chat(row, body.title)


@router.get("/chats", **spec("list_chats", ChatPage, summary="List chats"))
async def list_chats(ctx: Ctx, limit: Limit = 50, cursor: Cursor = None) -> ChatPage:
    p = ctx.principal  # cursor paging arrives with T-026; only the caller's own chats, newest first
    rows = await sql_access.list_sessions(ctx.conn, p.tenant_id, p.user_id, limit)
    return ChatPage(items=[_chat(r) for r in rows], next_cursor=None)


@router.get("/chats/{id}", **spec("get_chat", ChatDetail, summary="Get a chat"))
async def get_chat(id: str, ctx: Ctx) -> ChatDetail:
    p = ctx.principal
    row = await sql_access.get_session(ctx.conn, p.tenant_id, p.user_id, id)
    if row is None:
        raise NotFound("chat not found")  # not yours and not found look the same
    c = _chat(row)
    return ChatDetail(**c.model_dump(), messages=[])  # message bodies arrive with T-026


@router.patch("/chats/{id}", **spec("update_chat", Chat, summary="Rename a chat"))
async def update_chat(id: str, body: ChatUpdate, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.delete("/chats/{id}", **spec("delete_chat", ActionResult, summary="Delete a chat"))
async def delete_chat(id: str, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.post(
    "/chats/{id}/messages",
    **spec("create_message", Message, summary="Ask a question", idempotent=True),
)
async def create_message(id: str, body: MessageCreate, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.get(
    "/chats/{id}/messages/{mid}/trace",
    **spec("get_message_trace", TraceDetail, summary="Trace of one answer"),
)
async def get_message_trace(id: str, mid: str, ctx: Ctx) -> TraceDetail:
    p = ctx.principal
    row = await sql_access.get_message_trace(ctx.conn, p.tenant_id, p.user_id, id, mid)
    if row is None:
        raise NotFound("trace not found")
    return trace_detail(row)
