"""Trace browsing: a user sees their own traces, an admin or auditor the whole tenant's."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends

from rag_platform.adapters import sql_access
from rag_platform.api.routes._common import Cursor, Limit, spec
from rag_platform.api.schemas import TraceDetail, TracePage
from rag_platform.api.security import TenantContext, tenant_session
from rag_platform.api.trace_mapping import (
    decode_cursor,
    encode_cursor,
    index_version,
    retrieved_ids,
    trace_detail,
    trace_summary,
)
from rag_platform.auth.rbac import ADMIN, AUDITOR, effective_roles
from rag_platform.domain.errors import NotFound

router = APIRouter(prefix="/v1", tags=["traces"])
Ctx = Annotated[TenantContext, Depends(tenant_session)]


def tenant_wide(ctx: TenantContext) -> bool:
    return bool(effective_roles(ctx.principal.roles) & {ADMIN, AUDITOR})


async def detail_for(ctx: TenantContext, row: dict[str, Any]) -> TraceDetail:
    """Detail with only the retrieved chunks this caller may read (no ACL bypass via traces)."""
    version = index_version(row)
    docs = (
        await sql_access.readable_chunk_docs(
            ctx.conn, ctx.principal.tenant_id, sorted(ctx.labels), version, retrieved_ids(row)
        )
        if version
        else {}
    )
    return trace_detail(row, docs)


@router.get("/traces", **spec("list_traces", TracePage, summary="List traces"))
async def list_traces(ctx: Ctx, limit: Limit = 50, cursor: Cursor = None) -> TracePage:
    p = ctx.principal
    after = decode_cursor(cursor) if cursor else None
    rows = await sql_access.list_traces(
        ctx.conn, p.tenant_id, limit + 1, None if tenant_wide(ctx) else p.user_id, after
    )
    page = rows[:limit]
    more = len(rows) > limit
    return TracePage(
        items=[trace_summary(r) for r in page],
        next_cursor=encode_cursor(page[-1]["at"], page[-1]["row_key"]) if more else None,
    )


@router.get("/traces/{trace_id}", **spec("get_trace", TraceDetail, summary="Get a trace"))
async def get_trace(trace_id: str, ctx: Ctx) -> TraceDetail:
    p = ctx.principal
    row = await sql_access.get_trace(
        ctx.conn, p.tenant_id, trace_id, None if tenant_wide(ctx) else p.user_id
    )
    if row is None:
        raise NotFound("trace not found")
    return await detail_for(ctx, row)
