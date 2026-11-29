"""Documents, chunks and ingest jobs."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from rag_platform.adapters import sql_access
from rag_platform.api.routes._common import Cursor, Limit, not_implemented, spec
from rag_platform.api.schemas import (
    ActionResult,
    Chunk,
    Document,
    DocumentAccepted,
    DocumentCreate,
    DocumentPage,
    DocumentStatus,
    Job,
)
from rag_platform.api.security import TenantContext, tenant_session
from rag_platform.domain.errors import NotFound

router = APIRouter(prefix="/v1", tags=["documents"])
Ctx = Annotated[TenantContext, Depends(tenant_session)]


def _document(row: dict[str, Any]) -> Document:
    raw = "live" if row["status"] == "active" else row["status"]
    known = {s.value for s in DocumentStatus}
    return Document(
        id=row["doc_id"],
        title=row["title"],
        status=DocumentStatus(raw if raw in known else "failed"),
        acl_labels=list(row["acl_labels"]),
        effective_date=row["effective_date"],
        quarantine_reason=None,
        created_at=row["created_at"],
    )


@router.post(
    "/documents",
    **spec(
        "create_document",
        DocumentAccepted,
        summary="Upload a document",
        status=202,
        idempotent=True,
    ),
)
async def create_document(body: DocumentCreate, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.get("/documents", **spec("list_documents", DocumentPage, summary="List documents"))
async def list_documents(
    ctx: Ctx,
    status: DocumentStatus | None = None,
    limit: Limit = 50,
    cursor: Cursor = None,
) -> DocumentPage:
    rows = await sql_access.list_documents(
        ctx.conn, ctx.principal.tenant_id, sorted(ctx.labels), limit
    )
    docs = [_document(r) for r in rows]
    return DocumentPage(
        items=[d for d in docs if status is None or d.status == status], next_cursor=None
    )


@router.get("/documents/{id}", **spec("get_document", Document, summary="Get a document"))
async def get_document(id: str, ctx: Ctx) -> Document:
    row = await sql_access.get_document(ctx.conn, ctx.principal.tenant_id, sorted(ctx.labels), id)
    if row is None:
        raise NotFound("document not found")  # other tenant, no label access and missing agree
    return _document(row)


@router.delete("/documents/{id}", **spec("delete_document", ActionResult, summary="Delete"))
async def delete_document(id: str, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.get(
    "/documents/{id}/chunks/{chunk_id}",
    **spec("get_chunk", Chunk, summary="Get a chunk for the source pane"),
)
async def get_chunk(id: str, chunk_id: str, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.get("/jobs/{id}", **spec("get_job", Job, summary="Get an ingest job"))
async def get_job(id: str, request: Request) -> JSONResponse:
    return not_implemented(request)
