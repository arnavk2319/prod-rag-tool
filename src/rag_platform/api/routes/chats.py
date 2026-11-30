"""Chats, messages and per-message traces."""

import time
import unicodedata
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from rag_platform.adapters import sql_access, sql_flags, sql_version_reads
from rag_platform.adapters import sql_upload_access as upload_access
from rag_platform.api.chat_deps import Generation
from rag_platform.api.limits_deps import Cache, Limits
from rag_platform.api.routes._common import Cursor, Limit, spec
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
from rag_platform.services import answer_cache
from rag_platform.services.answer_cache import AnswerCache
from rag_platform.services.chat_pii import redacted_normalised
from rag_platform.services.generation.rewrite import Turn
from rag_platform.services.generation.service import GenerationResponse, GenerationService
from rag_platform.services.request_limits import RequestLimits

router = APIRouter(prefix="/v1", tags=["chats"])
Ctx = Annotated[TenantContext, Depends(tenant_session)]


def clean_title(raw: str) -> str:
    """A chat title is untrusted text shown to its owner only: trimmed, plain, never a prompt input.

    Control, format (zero-width, bidi marks and overrides) and line/paragraph separator characters
    are refused rather than stripped, so what is stored is exactly what the client sent, trimmed.
    The message is fixed: it never echoes the title.
    """
    title = raw.strip()
    if (
        not title
        or len(title) > 200
        or any(unicodedata.category(c) in ("Cc", "Cf", "Zl", "Zp") for c in title)
    ):
        raise ValidationFailed("title is not valid")
    return title


def _chat(row: dict[str, Any], title: str | None = None) -> Chat:
    # no updated_at column: it mirrors created_at. NULL title means never renamed
    return Chat(
        id=row["session_id"],
        title=title or row.get("title") or "New chat",
        created_at=row["created_at"],
        updated_at=row["created_at"],
    )


@router.post(
    "/chats",
    **spec("create_chat", Chat, summary="Create a chat", status=201, idempotent=True),
)
async def create_chat(body: ChatCreate, request: Request, ctx: Ctx, limits: Limits) -> Chat:
    p = ctx.principal
    title = clean_title(body.title) if body.title is not None else None
    key = request.headers.get("Idempotency-Key") or None  # declared by spec()
    fingerprint = limits.fingerprint("create_chat", title or "")
    if key:
        stored = await limits.idem_begin(p.tenant_id, p.user_id, key, fingerprint)
        if stored is not None:  # a retry: the same chat, no second row
            return Chat.model_validate(stored)
    try:
        row = await sql_access.create_session(ctx.conn, p.tenant_id, p.user_id, title)
        await ctx.conn.commit()
    except BaseException:
        if key:
            await limits.idem_abort(p.tenant_id, p.user_id, key)
        raise
    chat = _chat(row)
    if key:
        await limits.idem_done(
            p.tenant_id, p.user_id, key, fingerprint, chat.model_dump(mode="json")
        )
    return chat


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
async def update_chat(id: str, body: ChatUpdate, ctx: Ctx) -> Chat:
    p = ctx.principal
    # Owner only. Not yours, another tenant's (RLS plus the tenant predicate) and missing agree.
    # Same title again is fine (idempotent). Nothing is logged: the title is user text.
    row = await sql_access.rename_session(
        ctx.conn, p.tenant_id, p.user_id, id, clean_title(body.title)
    )
    if row is None:
        raise NotFound("chat not found")
    await ctx.conn.commit()
    return _chat(row)


@router.delete("/chats/{id}", **spec("delete_chat", ActionResult, summary="Delete a chat"))
async def delete_chat(id: str, ctx: Ctx) -> ActionResult:
    p = ctx.principal
    # Owner only. Not yours, another tenant's (RLS plus the tenant predicate) and missing agree.
    # The messages cascade. The answer cache is keyed by tenant, roles, labels and question (no
    # chat id) and idempotency entries are only reachable through a live chat, so none is purged.
    if not await sql_access.delete_session(ctx.conn, p.tenant_id, p.user_id, id):
        raise NotFound("chat not found")
    await ctx.conn.commit()
    return ActionResult(id=id, status="deleted")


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


def _cached_message(
    payload: dict[str, Any], chat_id: str, message_id: str, trace_id: str, t0: float
) -> Message:
    """A stored answer served again: new id and trace, the original served_model and versions."""
    return Message(
        id=message_id,
        chat_id=chat_id,
        content=payload["content"],
        answer_status=AnswerStatus(payload["answer_status"]),
        citations=[ApiCitation.model_validate(c) for c in payload["citations"]],
        versions=Versions.model_validate(payload["versions"]),
        served_model=payload["served_model"],
        cache=CacheStatus.hit,
        trace_id=trace_id,
        latency_ms=int((time.perf_counter() - t0) * 1000),
        created_at=datetime.now(UTC),
    )


@router.post(
    "/chats/{id}/messages",
    **spec("create_message", Message, summary="Ask a question", idempotent=True, rate_limited=True),
)
async def create_message(
    id: str,
    body: MessageCreate,
    request: Request,
    ctx: Ctx,
    generation: Generation,
    limits: Limits,
    cache: Cache,
) -> Message:
    p = ctx.principal
    if await sql_access.get_session(ctx.conn, p.tenant_id, p.user_id, id) is None:
        raise NotFound("chat not found")  # not yours and not found look the same
    key = request.headers.get("Idempotency-Key") or None  # declared by spec()
    fingerprint = limits.fingerprint(id, body.content)
    if key:
        stored = await limits.idem_begin(p.tenant_id, p.user_id, key, fingerprint)
        if stored is not None:  # a retry: replay the first response, do no work
            return Message.model_validate(stored)
    try:
        msg = await _ask(id, body, request, ctx, generation, limits, cache)
    except BaseException:
        if key:  # let the client's retry run again
            await limits.idem_abort(p.tenant_id, p.user_id, key)
        raise
    if key:
        await limits.idem_done(
            p.tenant_id, p.user_id, key, fingerprint, msg.model_dump(mode="json")
        )
    return msg


async def _ask(
    id: str,
    body: MessageCreate,
    request: Request,
    ctx: TenantContext,
    generation: GenerationService,
    limits: RequestLimits,
    cache: AnswerCache,
) -> Message:
    # cap check -> cache lookup -> retrieve -> rerank -> generate -> verify (GenerationService),
    # then store the exchange. The kill switch (`generation_enabled` in control_flags) is read on
    # every request: when off, the service runs evidence-only and calls no model, and the cache is
    # bypassed. The service writes the trace row in its own transaction; the question and answer
    # are stored in this one.
    p = ctx.principal
    await limits.check_token_cap(p.tenant_id, p.user_id)  # before any model call, even on a hit
    enabled = await sql_flags.generation_enabled(ctx.conn)
    prior = await sql_access.list_messages(ctx.conn, p.tenant_id, p.user_id, id, 12)
    history = [Turn(r["role"], r["content"]) for r in prior if r["role"] in ("user", "assistant")]
    message_id = f"m-{uuid.uuid4().hex}"
    trace_id = str(getattr(request.state, "trace_id", ""))
    t0 = time.perf_counter()
    # A follow-up's meaning depends on the chat so far, so only a first question is cached.
    cache_key: str | None = None
    if enabled and not history and cache.enabled:
        index_v = await sql_version_reads.live_version(ctx.conn)
        if index_v:
            prompt_v, chain_v = generation.cache_versions()
            cache_key = answer_cache.cache_key(
                p.tenant_id, effective_roles(p.roles), ctx.labels, index_v, prompt_v, chain_v,
                redacted_normalised(body.content),
            )  # fmt: skip
    if cache_key and (hit := await cache.get(cache_key)) is not None:
        try:
            served = _cached_message(hit, id, message_id, trace_id, t0)
        except (KeyError, TypeError, ValueError):  # unreadable entry: treat as a miss
            served = None
        if served is not None and await upload_access.any_retired(
            ctx.conn, p.tenant_id, [c.document_id for c in served.citations]
        ):
            served = None  # cites a deleted document: a miss, so retrieval answers afresh
        if served is not None:
            msg = served
            await _store_exchange(ctx, id, body.content, message_id, msg.content, msg.citations)
            await ctx.release()  # the trace write below takes its own connection
            await generation.trace_cache_hit(
                trace_id=trace_id or None,
                message_id=message_id,
                tenant_id=p.tenant_id,
                outcome=msg.answer_status.value,
                versions=hit["trace_versions"],
                served_model=msg.served_model,
                latency_ms=msg.latency_ms,
            )
            return msg
    # Retrieval, rerank and the model call can take seconds and open their own connections: give
    # this request's pooled connection back first (ADR-0011) and take a new one to store.
    await ctx.release()
    resp = await generation.answer(
        body.content,
        tenant_id=p.tenant_id,
        user_labels=ctx.labels,
        history=history,
        retrieval_only=not enabled,
        trace_id=trace_id or None,
        message_id=message_id,
        cache_status="miss" if cache_key else "bypass",
    )
    if resp.outcome == "rejected":  # the input guard said no; fixed phrases, never the input
        if resp.reason == "too_long":
            raise PayloadTooLarge("question is too long")
        raise ValidationFailed("question cannot be processed")
    await limits.add_tokens(
        p.tenant_id, p.user_id, sum(a.tokens_in + a.tokens_out for a in resp.attempts)
    )
    citations = _api_citations(resp)
    content = _content(resp)
    await _store_exchange(ctx, id, body.content, message_id, content, citations)
    v = resp.versions
    msg = Message(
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
        cache=CacheStatus.miss if cache_key else CacheStatus.bypass,
        trace_id=trace_id,
        latency_ms=int((time.perf_counter() - t0) * 1000),
        created_at=datetime.now(UTC),
    )
    if (
        cache_key
        and resp.cacheable
        and resp.mode in ("generated", "fallback", "none")
        and resp.outcome in ("answered", "abstained")
        and v.index_version
    ):
        await cache.put(
            cache_key,
            {
                "content": content,
                "answer_status": resp.outcome,
                "citations": [c.model_dump(mode="json") for c in citations],
                "versions": msg.versions.model_dump(mode="json"),
                "served_model": msg.served_model,
                "trace_versions": {
                    "index": v.index_version,
                    "prompt": v.prompt,
                    "chain": v.chain,
                    "embedding_model": v.embedding_model,
                    "policy_hash": v.policy_hash,
                },
            },
        )
    return msg


async def _store_exchange(
    ctx: TenantContext,
    chat_id: str,
    question: str,
    message_id: str,
    content: str,
    citations: list[ApiCitation],
) -> None:
    p = ctx.principal
    await ctx.reacquire()  # no-op unless the connection was released before generation
    await sql_access.insert_message(
        ctx.conn, p.tenant_id, chat_id, f"u-{uuid.uuid4().hex}", "user", question, []
    )
    await sql_access.insert_message(
        ctx.conn, p.tenant_id, chat_id, message_id, "assistant", content,
        [c.model_dump(mode="json") for c in citations],
    )  # fmt: skip
    await ctx.conn.commit()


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
