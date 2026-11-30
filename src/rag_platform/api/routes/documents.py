"""Documents, chunks and ingest jobs. Upload and status reads: ADR-0008."""

import asyncio
import base64
import binascii
import hashlib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import PurePath
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from rag_platform.adapters import sql_access, sql_audit
from rag_platform.adapters import sql_upload_access as access
from rag_platform.adapters.redis_job_queue import RedisJobQueue
from rag_platform.adapters.sql_document_repository import SqlDocumentRepository
from rag_platform.adapters.sql_ingest_jobs import SqlJobStore
from rag_platform.adapters.sql_object_store import PostgresObjectStore
from rag_platform.adapters.sql_policy_repository import SqlPolicyRepository
from rag_platform.api.routes._common import Cursor, Limit, spec
from rag_platform.api.schemas import (
    ActionResult,
    Chunk,
    Document,
    DocumentAccepted,
    DocumentCreate,
    DocumentPage,
    DocumentStatus,
    Job,
    JobState,
    Span,
    base64_limit,
)
from rag_platform.api.security import TenantContext, tenant_session
from rag_platform.auth.rbac import ADMIN, allows
from rag_platform.domain.errors import Conflict, NotFound, PayloadTooLarge, ValidationFailed
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.services.ingest.jobs import doc_id_for
from rag_platform.services.ingest.parsers import check_type, guard_pdf_streams, sniff
from rag_platform.services.ingest.reasons import IngestError, Reason
from rag_platform.services.ingest.submit import submit_upload
from rag_platform.settings import get_settings

router = APIRouter(prefix="/v1", tags=["documents"])
Ctx = Annotated[TenantContext, Depends(tenant_session)]

ALLOWED_MIME = frozenset(
    {"application/pdf", "text/plain", "text/markdown", "text/html", "text/x-markdown"}
)
_JOB_STATE = {
    "queued": JobState.queued,
    "running": JobState.running,
    "done": JobState.succeeded,
}


@dataclass(frozen=True)
class IngestDeps:
    store: Any
    jobs: Any
    queue: Any
    docs: Any
    policies: Any


@lru_cache
def get_ingest_deps() -> IngestDeps:
    """Adapters for the T-010 pipeline entry point. Tests replace this dependency."""
    s = get_settings()
    ing = get_ingest_settings()
    return IngestDeps(
        store=PostgresObjectStore(s.database_url),
        jobs=SqlJobStore(s.database_url),
        queue=RedisJobQueue.from_url(
            s.redis_url, stream=ing.ingest_stream, group=ing.ingest_group, socket_timeout_s=5.0
        ),
        docs=SqlDocumentRepository(s.database_url),
        policies=SqlPolicyRepository(s.database_url),
    )


def _document(row: dict[str, Any]) -> Document:
    return Document(
        id=row["doc_id"],
        title=row["title"],
        status=DocumentStatus(row["status"]),
        acl_labels=list(row["acl_labels"]),
        effective_date=row["effective_date"],
        quarantine_reason=row["reason"] if row["status"] in ("quarantined", "failed") else None,
        created_at=row["created_at"],
    )


def _is_admin(ctx: TenantContext) -> bool:
    return allows(ctx.principal.roles, (ADMIN,))


def _decode(body: DocumentCreate, max_bytes: int) -> bytes:
    if len(body.content_base64) > base64_limit(max_bytes):  # before decoding: no allocation
        raise PayloadTooLarge(Reason.FILE_TOO_LARGE.value)
    try:
        data = base64.b64decode(body.content_base64, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValidationFailed("content_base64 is not valid base64") from e
    if len(data) > max_bytes:
        raise PayloadTooLarge(Reason.FILE_TOO_LARGE.value)
    if not data:
        raise ValidationFailed("empty file")
    return data


async def _screen(body: DocumentCreate, data: bytes) -> None:
    """Reject before anything is stored: wrong MIME, wrong extension, zip-bomb-like PDF."""
    if body.content_type.split(";")[0].strip().lower() not in ALLOWED_MIME:
        raise ValidationFailed("unsupported content type")
    name = PurePath(body.filename).name
    if name != body.filename or "\\" in name:
        raise ValidationFailed("invalid filename")
    try:
        kind = check_type(name, data)
        sniff(data)
        if kind == "pdf":
            await asyncio.to_thread(guard_pdf_streams, data)
    except IngestError as e:
        raise ValidationFailed(e.reason.value) from e


def _check_labels(body: DocumentCreate, ctx: TenantContext) -> list[str]:
    labels = sorted(set(body.acl_labels))
    if not labels:
        raise ValidationFailed("acl_labels must not be empty")
    if not set(labels) <= ctx.labels:
        raise ValidationFailed("acl_labels must be within your own labels")
    return labels


@router.post(
    "/documents",
    **spec(
        "create_document",
        DocumentAccepted,
        summary="Upload a document",
        status=202,
        idempotent=True,
        rate_limited=True,
    ),
)
async def create_document(
    body: DocumentCreate,
    ctx: Ctx,
    deps: Annotated[IngestDeps, Depends(get_ingest_deps)],
    request: Request,
) -> DocumentAccepted:
    p = ctx.principal
    idempotency_key = request.headers.get("Idempotency-Key") or None  # declared by spec()
    labels = _check_labels(body, ctx)
    fingerprint = hashlib.sha256(body.model_dump_json().encode()).hexdigest()
    if idempotency_key:
        prior = await access.get_idempotent(ctx.conn, p.tenant_id, p.user_id, idempotency_key)
        if prior is not None:
            if prior["fingerprint"] != fingerprint:
                raise Conflict("Idempotency-Key was used with a different request body")
            return DocumentAccepted(
                document_id=prior["doc_id"], job_id=prior["job_id"], status=DocumentStatus.received
            )
    data = _decode(body, get_ingest_settings().max_upload_bytes)
    await _screen(body, data)
    sub = await submit_upload(
        store=deps.store, jobs=deps.jobs, queue=deps.queue, docs=deps.docs, policies=deps.policies,
        tenant_id=p.tenant_id, filename=body.filename, data=data, acl_labels=tuple(labels),
        mime=body.content_type, max_bytes=get_ingest_settings().max_upload_bytes,
        may_revive=_is_admin(ctx),
    )  # fmt: skip
    doc_id = doc_id_for(sub.raw_sha256)
    await access.claim_owner(ctx.conn, p.tenant_id, sub.job_id, p.user_id, body.title, labels)
    if not await access.get_job(
        ctx.conn, p.tenant_id, p.user_id, admin=_is_admin(ctx), job_id=sub.job_id
    ):
        # same bytes already uploaded by someone else in this tenant: their labels apply
        raise Conflict("this content was already uploaded by another user")
    if idempotency_key:
        await access.put_idempotent(
            ctx.conn, p.tenant_id, p.user_id, idempotency_key, fingerprint, sub.job_id, doc_id
        )
    return DocumentAccepted(document_id=doc_id, job_id=sub.job_id, status=DocumentStatus.received)


@router.get("/documents", **spec("list_documents", DocumentPage, summary="List documents"))
async def list_documents(
    ctx: Ctx,
    status: DocumentStatus | None = None,
    limit: Limit = 50,
    cursor: Cursor = None,
) -> DocumentPage:
    p = ctx.principal
    rows = await access.list_documents(
        ctx.conn, p.tenant_id, p.user_id, sorted(ctx.labels), admin=_is_admin(ctx),
        status=status.value if status else None, after=cursor, limit=limit + 1,
    )  # fmt: skip
    more = len(rows) > limit
    page = rows[:limit]
    return DocumentPage(
        items=[_document(r) for r in page], next_cursor=page[-1]["doc_id"] if more else None
    )


@router.get("/documents/{id}", **spec("get_document", Document, summary="Get a document"))
async def get_document(id: str, ctx: Ctx) -> Document:
    p = ctx.principal
    row = await access.get_document(
        ctx.conn, p.tenant_id, p.user_id, sorted(ctx.labels), admin=_is_admin(ctx), doc_id=id
    )
    if row is None:
        raise NotFound("document not found")  # other tenant, no label access and missing agree
    return _document(row)


@router.delete("/documents/{id}", **spec("delete_document", ActionResult, summary="Delete"))
async def delete_document(id: str, ctx: Ctx) -> ActionResult:
    # Admin only. Retire the document and drop its raw object in ONE transaction on the request
    # connection (ADR-0011: no nested `tx`), with an audit row. Retrieval stops returning it at once
    # (status filter inside the retrieval SQL). Another tenant's, hidden, unknown, pending and
    # already deleted documents all answer the same 404 (no existence oracle). A comment, not a
    # docstring: a docstring would change the published OpenAPI description.
    p = ctx.principal
    row = await access.get_document(
        ctx.conn, p.tenant_id, p.user_id, sorted(ctx.labels), admin=_is_admin(ctx), doc_id=id
    )
    if row is None or row["status"] != "live":  # pending/quarantined uploads have no document row
        raise NotFound("document not found")
    if not await access.retire_document(ctx.conn, p.tenant_id, id):
        raise NotFound("document not found")
    await sql_audit.append(
        ctx.conn, tenant_id=p.tenant_id, actor=p.user_id, action="admin.document.delete",
        target=id, detail={},
    )  # fmt: skip
    await ctx.conn.commit()
    return ActionResult(id=id, status="deleted")


@router.get(
    "/documents/{id}/chunks/{chunk_id}",
    **spec("get_chunk", Chunk, summary="Get a chunk for the source pane"),
)
async def get_chunk(id: str, chunk_id: str, ctx: Ctx) -> Chunk:
    # ACL and tenant are part of the query: hidden, other-tenant and missing chunks all 404.
    row = await sql_access.get_chunk(
        ctx.conn, ctx.principal.tenant_id, sorted(ctx.labels), id, chunk_id
    )
    if row is None:
        raise NotFound("chunk not found")
    heading = [h for h in (row["heading_path"] or row["section"] or "").split(" > ") if h]
    return Chunk(
        document_id=row["doc_id"],
        chunk_id=row["chunk_id"],
        parent_id=row["parent_id"],
        document_title=row["title"],
        text=row["text"],
        heading_path=heading,
        page=row["page"],
        span=Span(start=row["span_start"], end=row["span_end"]),
    )


@router.get("/jobs/{id}", **spec("get_job", Job, summary="Get an ingest job"))
async def get_job(id: str, ctx: Ctx) -> Job:
    p = ctx.principal
    row = await access.get_job(ctx.conn, p.tenant_id, p.user_id, admin=_is_admin(ctx), job_id=id)
    if row is None:
        raise NotFound("job not found")
    return Job(
        id=row["job_id"],
        kind="ingest",
        state=_JOB_STATE.get(row["status"], JobState.failed),
        document_id=row["doc_id"] or (row["doc_key"] if row["status"] != "queued" else None),
        error=row["reason"] if row["status"] in ("quarantined", "rejected", "failed") else None,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
