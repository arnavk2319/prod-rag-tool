"""Admin: index versions, quarantine, registry, flags, audit, system health."""

import asyncio
from typing import Annotated, Any

import structlog
from fastapi import APIRouter, Depends

from rag_platform.adapters import (
    registry_sync,
    sql_audit,
    sql_flags,
    sql_registry,
    sql_version_reads,
)
from rag_platform.adapters import (
    sql_quarantine as quarantine,
)
from rag_platform.adapters import (
    sql_upload_access as access,
)
from rag_platform.api.admin_deps import Privileged, StagerDep, VersionService
from rag_platform.api.routes._common import Cursor, Limit, spec
from rag_platform.api.routes.documents import get_ingest_deps
from rag_platform.api.schemas import (
    ActionResult,
    AuditEntry,
    AuditPage,
    AuditVerifyResult,
    Flag,
    FlagUpdate,
    IndexVersion,
    IndexVersionPage,
    IndexVersionStatus,
    PolicySummary,
    QuarantineItem,
    QuarantinePage,
    RegistryPointer,
    RegistryPointers,
    RegistryPointersUpdate,
    ServiceHealth,
    ServiceStatus,
    SystemHealth,
)
from rag_platform.api.security import TenantContext, tenant_session
from rag_platform.domain.errors import (
    Conflict,
    NotFound,
    UpstreamTimeout,
    UpstreamUnavailable,
    ValidationFailed,
)
from rag_platform.domain.privileged_ops import OP_VERIFY, VERSION_RE
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.services import system_health
from rag_platform.services.audit_detail_view import redact_detail
from rag_platform.services.index_versions import GateFailed, StaleVersion
from rag_platform.services.ingest.jobs import IngestJob
from rag_platform.services.ingest.parsers import sniff
from rag_platform.services.ingest.pipeline import VersionRejected
from rag_platform.services.ingest.quarantine import assess
from rag_platform.services.ingest.reasons import IngestError, Outcome
from rag_platform.settings import get_settings

_NO_ITEM = "quarantine item not found"  # one message: other tenant and unknown ids look the same
_MAX_ID = 128
_REASON_DETAIL = {
    "no_text_layer": "scanned-like PDF without a text layer",
    "garbled_text": "mojibake or control characters",
    "prompt_injection_suspected": "an injection pattern was found in the text",
    "pii_density_high": "too much personal data to index safely",
    "encrypted_pdf": "encrypted PDF",
}


def _filename_for(data: bytes) -> str:
    """The upload's filename is not stored; the safety check needs only its type, so derive it."""
    try:
        kind = sniff(data)
    except IngestError:
        return "upload.bin"  # binary: assess answers type_mismatch / parse_error again
    return {"pdf": "upload.pdf", "html": "upload.html"}.get(kind, "upload.txt")


_log = structlog.get_logger(__name__)
router = APIRouter(prefix="/v1/admin", tags=["admin"])
Ctx = Annotated[TenantContext, Depends(tenant_session)]
_MAX_REBASES = 3  # concurrent commits can move the live version again while re-staging
_STATUS = {"rejected": IndexVersionStatus.failed}


def _version(row: dict[str, Any]) -> IndexVersion:
    metrics = row["metrics"] or {}
    policy = None
    if row["policy_hash"] is not None:
        policy = PolicySummary(
            change_kind=row["change_kind"],
            change_reason=row["change_reason"],
            embedder=row["embedder_id"],
            chunker_version=row["policy_chunker"],
            status=row["policy_status"],
            policy_hash=row["policy_hash"],
            mlflow_synced=row["mlflow_synced"],
        )
    return IndexVersion(
        version=row["index_version"],
        status=_STATUS.get(row["status"], row["status"]),
        gate_passed=row["passed"],
        gate_metrics={
            k: float(v)
            for k, v in metrics.items()
            if isinstance(v, int | float) and not isinstance(v, bool)
        },
        parent=row["parent_version"],
        created_at=row["created_at"],
        policy=policy,
    )


async def _audit(ctx: TenantContext, action: str, target: str, **detail: Any) -> None:
    await sql_audit.append(
        ctx.conn,
        tenant_id=ctx.principal.tenant_id,
        actor=ctx.principal.user_id,
        action=action,
        target=target,
        detail=detail,
    )


async def _read_version(ctx: TenantContext, version: str) -> IndexVersion:
    row = await sql_version_reads.get_version(ctx.conn, version)
    if row is None:
        raise NotFound("index version not found")
    return _version(row)


@router.get(
    "/index/versions",
    **spec("list_index_versions", IndexVersionPage, summary="List index versions"),
)
async def list_index_versions(
    ctx: Ctx, limit: Limit = 50, cursor: Cursor = None
) -> IndexVersionPage:
    rows, nxt = await sql_version_reads.list_versions(ctx.conn, limit=limit, cursor=cursor)
    return IndexVersionPage(items=[_version(r) for r in rows], next_cursor=nxt)


@router.post(
    "/index/versions/{version}/stage",
    **spec("stage_index_version", IndexVersion, summary="Stage an index version"),
)
async def stage_index_version(version: str, ctx: Ctx, stager: StagerDep) -> IndexVersion:
    # OpenAPI text is part of the frozen contract, so this is a comment, not a docstring.
    # Stage a version from the live base (policy declared, partition made by `dbadmin`, rows
    # carried forward, verified). Idempotent: a version that is already staged, committed or
    # rejected is returned as it is (no second audit entry); a half-built one is resumed.
    if not VERSION_RE.fullmatch(version):
        raise ValidationFailed("version must match [A-Za-z0-9._-]{1,64}")
    row = await sql_version_reads.get_version(ctx.conn, version)
    if row is not None and row["status"] != "building":
        return _version(row)
    await ctx.release()  # no pooled connection is held while the (slow) stage runs
    try:
        async with asyncio.timeout(get_ingest_settings().admin_stage_timeout_s):
            await stager.stage(version)
    except TimeoutError as exc:  # the half-built version stays `building`; the same call resumes
        raise UpstreamTimeout("staging did not finish in time") from exc
    except VersionRejected as exc:
        raise Conflict("index version failed verification") from exc
    await ctx.reacquire()
    await _audit(ctx, "admin.index.stage", version)  # only after a successful stage
    return await _read_version(ctx, version)


@router.post(
    "/index/versions/{version}/commit",
    **spec("commit_index_version", IndexVersion, summary="Commit a staged version (gate passed)"),
)
async def commit_index_version(
    version: str, ctx: Ctx, svc: VersionService, stager: StagerDep
) -> IndexVersion:
    """Gate, then one atomic alias swap (IndexVersionService). A failed gate is a 409 and the
    alias is untouched; the rejection is still audited."""
    # The docstring is part of the frozen OpenAPI text. A version staged before another one went
    # live is re-staged on the live version first (a new `-r<n>` version); that is what gets
    # committed and returned, so every accepted upload can become live.
    if await sql_version_reads.get_version(ctx.conn, version) is None:
        raise NotFound("index version not found")
    target = version
    for attempt in range(_MAX_REBASES + 1):
        try:
            await svc.commit(target, actor=ctx.principal.user_id)
            break
        except GateFailed as exc:
            await _audit(ctx, "admin.index.commit_rejected", target, reason="data_gate_failed")
            await ctx.conn.commit()  # keep the row although the 409 aborts the request
            raise exc
        except StaleVersion:
            if attempt == _MAX_REBASES:
                raise
            await ctx.release()  # no pooled connection is held while the (slow) re-stage runs
            try:
                async with asyncio.timeout(get_ingest_settings().admin_stage_timeout_s):
                    target = await stager.rebase(target)
            except TimeoutError as exc:
                raise UpstreamTimeout("re-staging did not finish in time") from exc
            except VersionRejected as exc:
                raise Conflict("index version failed verification") from exc
            await ctx.reacquire()
    if target != version:
        await _audit(ctx, "admin.index.commit", target, rebased_from=version)
    else:
        await _audit(ctx, "admin.index.commit", target)
    return await _read_version(ctx, target)


@router.post(
    "/index/versions/{version}/rollback",
    **spec("rollback_index_version", IndexVersion, summary="Roll back to a version"),
)
async def rollback_index_version(version: str, ctx: Ctx, svc: VersionService) -> IndexVersion:
    """Roll the live alias back to its parent. `version` must be that parent (409 otherwise), so
    a stale console cannot roll back to a version it did not intend."""
    if await sql_version_reads.live_parent(ctx.conn) != version:
        raise Conflict("version is not the previous version of the live index")
    await ctx.release()  # the privileged rollback may wait on dbadmin: hold no pooled connection
    target = await svc.rollback(actor=ctx.principal.user_id)
    await ctx.reacquire()
    await _audit(ctx, "admin.index.rollback", target)
    return await _read_version(ctx, target)


async def _undo_release(ctx: TenantContext, tenant: str, item: dict[str, Any], id: str) -> bool:
    """Put a release back after a failed publish. True: undone. False: a worker already took the
    message. A failure here (database down) is logged with ids only and still ends as a 503; the
    item is then `released` with a `queued` job and no message (recover: upload the same bytes
    again, which republishes a queued job)."""
    try:
        await ctx.reacquire()
        if not await quarantine.revert_release(ctx.conn, tenant, item):
            await ctx.release()
            return False
        await _audit(ctx, "admin.quarantine.release_reverted", id, reason="queue_unavailable")
        await ctx.release()
    except Exception as exc:  # noqa: BLE001
        _log.critical(
            "quarantine_release_revert_failed", item_id=id, job_id=item["job_id"],
            error=type(exc).__name__,
        )  # fmt: skip
        return True
    return True


def _item_id(id: str) -> str:
    if len(id) > _MAX_ID:
        raise NotFound(_NO_ITEM)
    return id


@router.get("/quarantine", **spec("list_quarantine", QuarantinePage, summary="List quarantine"))
async def list_quarantine(ctx: Ctx, limit: Limit = 50, cursor: Cursor = None) -> QuarantinePage:
    # OpenAPI text is part of the frozen contract, so this is a comment, not a docstring.
    # Pending items of the caller's tenant, ordered by id. Ids and reason codes only.
    rows = await access.list_quarantine(ctx.conn, ctx.principal.tenant_id, limit + 1, cursor)
    page = rows[:limit]
    return QuarantinePage(
        items=[
            QuarantineItem(
                id=r["item_id"], document_id=r["doc_id"], reason=r["reason"],
                detail=_REASON_DETAIL.get(r["reason"], "needs a human"), created_at=r["created_at"],
            )
            for r in page
        ],
        next_cursor=page[-1]["item_id"] if len(rows) > limit else None,
    )  # fmt: skip


@router.post(
    "/quarantine/{id}:release",
    **spec("release_quarantine", ActionResult, summary="Release a quarantined document"),
)
async def release_quarantine(
    id: str, ctx: Ctx, deps: Annotated[Any, Depends(get_ingest_deps)]
) -> ActionResult:
    # OpenAPI text is part of the frozen contract, so this is a comment, not a docstring.
    # Re-run the ingest safety check on the stored bytes; never a bypass.
    #
    # Still quarantined or rejected -> 409 and the item stays pending (the attempt is audited).
    # Accepted -> the item is released and the ingest job is queued again; the worker then runs
    # the same check once more before anything is indexed. There is no override flag.
    tenant = ctx.principal.tenant_id
    item = await quarantine.get_pending(ctx.conn, tenant, _item_id(id))
    if item is None:
        raise NotFound(_NO_ITEM)
    sha, labels = item["raw_sha256"], tuple(item["acl_labels"] or ())
    data = await quarantine.raw_content(ctx.conn, tenant, sha) if sha else None
    if data is None or not labels or item["job_status"] != "quarantined":
        raise Conflict("item cannot be re-queued: raw object, labels or job state is missing")
    filename = _filename_for(data)
    decision = assess(data, filename, max_bytes=get_ingest_settings().max_upload_bytes)
    if decision.outcome is not Outcome.ACCEPTED:
        reason = decision.reason.value if decision.reason else "unknown"
        await _audit(ctx, "admin.quarantine.release_refused", id, reason=reason)
        await ctx.conn.commit()  # keep the row although the 409 aborts the request
        raise Conflict(f"still quarantined: {reason}")
    if not await quarantine.mark_released(ctx.conn, tenant, item):
        raise NotFound(_NO_ITEM)
    await _audit(ctx, "admin.quarantine.release", id, reason=item["reason"])
    await ctx.release()  # commit first: the worker must find the job queued, not quarantined
    job = IngestJob(
        job_id=item["job_id"], tenant_id=tenant, raw_sha256=sha, filename=filename,
        acl_labels=labels,
    )  # fmt: skip
    try:
        await deps.queue.publish(job)
    except Exception as exc:  # noqa: BLE001 - undo, then report the queue as unavailable
        if await _undo_release(ctx, tenant, item, id):
            raise UpstreamUnavailable("ingest queue unavailable", retry_after=5) from exc
        # the message was already taken by a worker: the release did happen
    return ActionResult(id=id, status="released")


@router.post(
    "/quarantine/{id}:delete",
    **spec("delete_quarantine", ActionResult, summary="Delete a quarantined document"),
)
async def delete_quarantine(id: str, ctx: Ctx) -> ActionResult:
    # OpenAPI text is part of the frozen contract, so this is a comment, not a docstring.
    # Remove the item and its raw bytes; the ingest job is kept as `rejected`.
    tenant = ctx.principal.tenant_id
    item = await quarantine.get_pending(ctx.conn, tenant, _item_id(id))
    if item is None:
        raise NotFound(_NO_ITEM)
    await quarantine.delete_item(ctx.conn, tenant, item)
    await _audit(ctx, "admin.quarantine.delete", id, reason=item["reason"])
    return ActionResult(id=id, status="deleted")


@router.get(
    "/registry/pointers",
    **spec("get_registry_pointers", RegistryPointers, summary="Get registry pointers"),
)
async def get_registry_pointers(ctx: Ctx) -> RegistryPointers:
    pointers = await sql_registry.list_pointers(ctx.conn)
    return RegistryPointers(pointers=[RegistryPointer(name=n, ref=r) for n, r in pointers.items()])


@router.put(
    "/registry/pointers",
    **spec("put_registry_pointers", RegistryPointers, summary="Set registry pointers"),
)
async def put_registry_pointers(body: RegistryPointersUpdate, ctx: Ctx) -> RegistryPointers:
    # Mirror prompt versions into `registry_pointers` (ADR-0009). Each needs a passing gate run;
    # one refused pointer rolls the whole request back (no partial update, no audit row).
    # (A comment, not a docstring: docstrings enter the OpenAPI snapshot, which is the contract.)
    names = [p.name for p in body.pointers]
    if len(set(names)) != len(names):
        raise ValidationFailed("duplicate pointer name")
    for p in body.pointers:
        await registry_sync.sync_pointer(
            ctx.conn,
            name=p.name,
            version=p.ref,
            tenant_id=ctx.principal.tenant_id,
            actor=ctx.principal.user_id,
        )
    return await get_registry_pointers(ctx)


@router.get("/flags/{key}", **spec("get_flag", Flag, summary="Get a flag"))
async def get_flag(key: str, ctx: Ctx) -> Flag:
    if key not in sql_flags.KNOWN_FLAGS:
        raise NotFound("flag not found")
    return Flag(key=key, value=await sql_flags.get_flag(ctx.conn, key))


@router.put("/flags/{key}", **spec("put_flag", Flag, summary="Set a flag"))
async def put_flag(key: str, body: FlagUpdate, ctx: Ctx) -> Flag:
    if key not in sql_flags.KNOWN_FLAGS:
        raise NotFound("flag not found")
    if type(body.value) is not type(sql_flags.KNOWN_FLAGS[key]):
        raise ValidationFailed(f"flag {key} takes a {type(sql_flags.KNOWN_FLAGS[key]).__name__}")
    old = await sql_flags.get_flag(ctx.conn, key)
    value = await sql_flags.put_flag(ctx.conn, key, body.value, ctx.principal.user_id)
    await _audit(ctx, "admin.flag.set", key, old=old, new=value)
    return Flag(key=key, value=value)


@router.get("/audit", **spec("list_audit", AuditPage, summary="List audit entries"))
async def list_audit(ctx: Ctx, limit: Limit = 50, cursor: Cursor = None) -> AuditPage:
    """Newest first; a tenant sees only its own rows (RLS)."""
    rows, nxt = await sql_audit.list_page(ctx.conn, limit=limit, cursor=cursor)
    is_admin = "admin" in ctx.principal.roles  # detail is admin only (ADR-0012)
    items = [
        AuditEntry(
            seq=r["audit_id"], at=r["at"], actor=r["actor"], action=r["action"],
            target=r["target"], hash=bytes(r["hash"]).hex(),
            detail=redact_detail(r.get("detail")) if is_admin else {},
        )
        for r in rows
    ]  # fmt: skip
    return AuditPage(items=items, next_cursor=nxt)


@router.post(
    "/audit:verify",
    **spec("verify_audit", AuditVerifyResult, summary="Verify the audit hash chain"),
)
async def verify_audit(rpc: Privileged) -> AuditVerifyResult:
    """Recompute the whole chain on the owner connection; reports counts and the first bad id."""
    out = await rpc.call(OP_VERIFY)
    bad = out["first_bad"]
    return AuditVerifyResult(ok=bad is None, checked=int(out["checked"]), first_bad_seq=bad)


@router.get(
    "/system/health", **spec("get_system_health", SystemHealth, summary="Per-service health")
)
async def get_system_health(ctx: Ctx) -> SystemHealth:
    s = get_settings()

    async def postgres() -> tuple[system_health.ServiceStatus, str | None]:
        await ctx.conn.execute("SELECT 1")
        return system_health.ServiceStatus.ok, None

    inputs = system_health.HealthInputs(
        public_base_url=s.public_base_url,
        redis_url=s.redis_url,
        mlflow_uri=s.mlflow_tracking_uri,
        ollama_url=s.ollama_base_url,
        postgres=postgres,
        worker_stale_after_s=s.worker_heartbeat_stale_s,
    )
    reports = await system_health.collect(inputs)
    return SystemHealth(
        services=[
            ServiceHealth(
                name=r.name, status=ServiceStatus(r.status.value), link=r.link, detail=r.detail
            )
            for r in reports
        ]
    )
