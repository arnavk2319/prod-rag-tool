"""Chats, messages and per-message traces."""

import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from rag_platform.adapters import sql_access, sql_flags
from rag_platform.api.chat_deps import Generation
from rag_platform.api.routes._common import Cursor, Limit, not_implemented, spec
from rag_platform.api.routes.traces import detail_for
from rag_platform.api.schemas import (
    ActionResult,
    AnswerStatus,
    CacheStatus,
    Chat,
    ChatCreate,
    ChatDetail,
    ChatPage,
    ChatUpdate,
    Message,
    MessageCreate,
    Span,
    TraceDetail,
    Versions,
)
from rag_platform.api.schemas import Citation as ApiCitation
from rag_platform.api.security import TenantContext, tenant_session
from rag_platform.auth.rbac import ADMIN, effective_roles
from rag_platform.domain.errors import NotFound, PayloadTooLarge, ValidationFailed
from rag_platform.services.generation.rewrite import Turn
from rag_platform.services.generation.service import GenerationResponse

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
    rows = await sql_access.list_messages(ctx.conn, p.tenant_id, p.user_id, id)
    # answers only: the contract's Message has no question field
    return ChatDetail(
        **c.model_dump(),
        messages=[_stored_message(id, r) for r in rows if r["role"] == "assistant"],
    )


@router.patch("/chats/{id}", **spec("update_chat", Chat, summary="Rename a chat"))
async def update_chat(id: str, body: ChatUpdate, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.delete("/chats/{id}", **spec("delete_chat", ActionResult, summary="Delete a chat"))
async def delete_chat(id: str, request: Request) -> JSONResponse:
    return not_implemented(request)


def _api_citations(resp: GenerationResponse) -> list[ApiCitation]:
    found = list(resp.citations) + list(resp.evidence)
    return [
        ApiCitation(
            document_id=c.document_id,
            chunk_id=c.chunk_ids[0],
            parent_id=c.parent_id,
            span=Span(start=c.span[0], end=c.span[1]),
        )
        for c in found
        if c.chunk_ids
    ]


def _content(resp: GenerationResponse) -> str:
    if resp.outcome == "evidence_only":
        return "\n\n".join([resp.banner or "", *(p.text for p in resp.evidence)]).strip()
    return resp.answer


def _stored_message(chat_id: str, r: dict[str, Any]) -> Message:
    """An answer row joined with its trace; a missing trace degrades to neutral values."""
    v = r.get("versions") or {}
    llm = r.get("llm") or {}
    served = llm.get("served_model")
    total = (r.get("latency_ms") or {}).get("total")
    status = r.get("outcome")
    return Message(
        id=r["message_id"],
        chat_id=chat_id,
        content=r["content"],
        answer_status=AnswerStatus(status)
        if status in {a.value for a in AnswerStatus}
        else AnswerStatus.abstained,
        citations=[ApiCitation.model_validate(c) for c in r["citations"]],
        versions=Versions(
            index_version=v.get("index") or "none",
            embedding_model=v.get("embedding_model") or "none",
            prompt_version=v.get("prompt") or "none",
            policy_hash=v.get("policy_hash"),
        ),
        served_model=served if isinstance(served, str) and served != "none" else None,
        cache=CacheStatus(r["cache"])
        if r.get("cache") in {c.value for c in CacheStatus}
        else CacheStatus.bypass,
        trace_id=r.get("trace_id") or "",
        latency_ms=int(total) if isinstance(total, int | float) else 0,
        created_at=r["created_at"],
    )


@router.post(
    "/chats/{id}/messages",
    **spec("create_message", Message, summary="Ask a question", idempotent=True),
)
async def create_message(
    id: str, body: MessageCreate, request: Request, ctx: Ctx, generation: Generation
) -> Message:
    # retrieve -> rerank -> generate -> verify (GenerationService), then store the exchange.
    # The kill switch (`generation_enabled` in control_flags) is read on every request: when off,
    # the service runs evidence-only and calls no model. The service writes the trace row in its
    # own transaction; the question and answer are stored in this one.
    p = ctx.principal
    if await sql_access.get_session(ctx.conn, p.tenant_id, p.user_id, id) is None:
        raise NotFound("chat not found")  # not yours and not found look the same
    enabled = await sql_flags.generation_enabled(ctx.conn)
    prior = await sql_access.list_messages(ctx.conn, p.tenant_id, p.user_id, id, 12)
    history = [Turn(r["role"], r["content"]) for r in prior if r["role"] in ("user", "assistant")]
    message_id = f"m-{uuid.uuid4().hex}"
    t0 = time.perf_counter()
    resp = await generation.answer(
        body.content,
        tenant_id=p.tenant_id,
        user_labels=ctx.labels,
        history=history,
        retrieval_only=not enabled,
        trace_id=str(getattr(request.state, "trace_id", "")) or None,
        message_id=message_id,
    )
    if resp.outcome == "rejected":  # the input guard said no; fixed phrases, never the input
        if resp.reason == "too_long":
            raise PayloadTooLarge("question is too long")
        raise ValidationFailed("question cannot be processed")
    citations = _api_citations(resp)
    content = _content(resp)
    await sql_access.insert_message(
        ctx.conn, p.tenant_id, id, f"u-{uuid.uuid4().hex}", "user", body.content, []
    )
    await sql_access.insert_message(
        ctx.conn, p.tenant_id, id, message_id, "assistant", content,
        [c.model_dump(mode="json") for c in citations],
    )  # fmt: skip
    await ctx.conn.commit()
    v = resp.versions
    return Message(
        id=message_id,
        chat_id=id,
        content=content,
        answer_status=AnswerStatus(resp.outcome),
        citations=citations,
        versions=Versions(
            index_version=v.index_version or "none",
            embedding_model=v.embedding_model or "none",
            prompt_version=v.prompt,
            policy_hash=v.policy_hash,
        ),
        served_model=v.served_model,
        cache=CacheStatus.bypass,
        trace_id=str(getattr(request.state, "trace_id", "")),
        latency_ms=int((time.perf_counter() - t0) * 1000),
        created_at=datetime.now(UTC),
    )


@router.get(
    "/chats/{id}/messages/{mid}/trace",
    **spec("get_message_trace", TraceDetail, summary="Trace of one answer"),
)
async def get_message_trace(id: str, mid: str, ctx: Ctx) -> TraceDetail:
    p = ctx.principal
    admin = ADMIN in effective_roles(p.roles)
    row = await sql_access.get_message_trace(ctx.conn, p.tenant_id, p.user_id, id, mid, admin=admin)
    if row is None:
        raise NotFound("trace not found")  # not yours, not in this tenant and missing agree
    return await detail_for(ctx, row)
