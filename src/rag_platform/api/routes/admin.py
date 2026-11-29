"""Admin: index versions, quarantine, registry, flags, audit, system health."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from rag_platform.adapters import (
    registry_sync,
    sql_audit,
    sql_flags,
    sql_registry,
    sql_version_reads,
)
from rag_platform.api.admin_deps import Privileged, VersionService
from rag_platform.api.routes._common import Cursor, Limit, not_implemented, spec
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
    QuarantinePage,
    RegistryPointer,
    RegistryPointers,
    RegistryPointersUpdate,
    ServiceHealth,
    ServiceStatus,
    SystemHealth,
)
from rag_platform.api.security import TenantContext, tenant_session
from rag_platform.domain.errors import Conflict, NotFound, ValidationFailed
from rag_platform.domain.privileged_ops import OP_VERIFY
from rag_platform.services import system_health
from rag_platform.services.index_versions import GateFailed
from rag_platform.settings import get_settings

router = APIRouter(prefix="/v1/admin", tags=["admin"])
Ctx = Annotated[TenantContext, Depends(tenant_session)]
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
async def stage_index_version(version: str, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.post(
    "/index/versions/{version}/commit",
    **spec("commit_index_version", IndexVersion, summary="Commit a staged version (gate passed)"),
)
async def commit_index_version(version: str, ctx: Ctx, svc: VersionService) -> IndexVersion:
    """Gate, then one atomic alias swap (IndexVersionService). A failed gate is a 409 and the
    alias is untouched; the rejection is still audited."""
    if await sql_version_reads.get_version(ctx.conn, version) is None:
        raise NotFound("index version not found")
    try:
        await svc.commit(version, actor=ctx.principal.user_id)
    except GateFailed as exc:
        await _audit(ctx, "admin.index.commit_rejected", version, reason="data_gate_failed")
        await ctx.conn.commit()  # keep the row although the 409 aborts the request
        raise exc
    await _audit(ctx, "admin.index.commit", version)
    return await _read_version(ctx, version)


@router.post(
    "/index/versions/{version}/rollback",
    **spec("rollback_index_version", IndexVersion, summary="Roll back to a version"),
)
async def rollback_index_version(version: str, ctx: Ctx, svc: VersionService) -> IndexVersion:
    """Roll the live alias back to its parent. `version` must be that parent (409 otherwise), so
    a stale console cannot roll back to a version it did not intend."""
    if await sql_version_reads.live_parent(ctx.conn) != version:
        raise Conflict("version is not the previous version of the live index")
    target = await svc.rollback(actor=ctx.principal.user_id)
    await _audit(ctx, "admin.index.rollback", target)
    return await _read_version(ctx, target)


@router.get("/quarantine", **spec("list_quarantine", QuarantinePage, summary="List quarantine"))
async def list_quarantine(
    request: Request, limit: Limit = 50, cursor: Cursor = None
) -> JSONResponse:
    return not_implemented(request)


@router.post(
    "/quarantine/{id}:release",
    **spec("release_quarantine", ActionResult, summary="Release a quarantined document"),
)
async def release_quarantine(id: str, request: Request) -> JSONResponse:
    return not_implemented(request)


@router.post(
    "/quarantine/{id}:delete",
    **spec("delete_quarantine", ActionResult, summary="Delete a quarantined document"),
)
async def delete_quarantine(id: str, request: Request) -> JSONResponse:
    return not_implemented(request)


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
    items = [
        AuditEntry(
            seq=r["audit_id"], at=r["at"], actor=r["actor"], action=r["action"],
            target=r["target"], hash=bytes(r["hash"]).hex(),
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
