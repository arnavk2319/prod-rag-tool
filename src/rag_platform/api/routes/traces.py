"""Trace browsing."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from rag_platform.adapters import sql_access
from rag_platform.api.routes._common import Cursor, Limit, not_implemented, spec
from rag_platform.api.schemas import TraceDetail, TracePage
from rag_platform.api.security import TenantContext, tenant_session
from rag_platform.api.trace_mapping import trace_detail
from rag_platform.domain.errors import NotFound

router = APIRouter(prefix="/v1", tags=["traces"])


@router.get("/traces", **spec("list_traces", TracePage, summary="List traces"))
async def list_traces(request: Request, limit: Limit = 50, cursor: Cursor = None) -> JSONResponse:
    return not_implemented(request)


@router.get("/traces/{trace_id}", **spec("get_trace", TraceDetail, summary="Get a trace"))
async def get_trace(
    trace_id: str, ctx: Annotated[TenantContext, Depends(tenant_session)]
) -> TraceDetail:
    row = await sql_access.get_trace(ctx.conn, ctx.principal.tenant_id, trace_id)
    if row is None:
        raise NotFound("trace not found")
    return trace_detail(row)
