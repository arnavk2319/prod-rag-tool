"""Unversioned ops probes."""

from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from rag_platform.api.ready_deps import get_readiness
from rag_platform.api.routes._common import spec
from rag_platform.api.schemas import HealthStatus, NotReady
from rag_platform.api.security import get_optional_principal
from rag_platform.auth.rbac import allows
from rag_platform.auth.tokens import Principal
from rag_platform.services.readiness import Readiness
from rag_platform.settings import get_settings

router = APIRouter(tags=["ops"])


@router.get("/healthz", **spec("healthz", HealthStatus, summary="Liveness probe", auth=False))
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


_READYZ = spec("readyz", HealthStatus, summary="Readiness probe", auth=False)
_READYZ["responses"][503] = {
    "model": NotReady,
    "description": "Postgres is unreachable; the body names only ok or fail per dependency",
    "headers": {
        **_READYZ["responses"][503]["headers"],
        "Retry-After": {
            "description": "Seconds to wait before probing again",
            "schema": {"type": "integer"},
        },
    },
}


@router.get("/readyz", **_READYZ)
async def readyz(ready: Annotated[Readiness, Depends(get_readiness)]) -> JSONResponse:
    """200 only when Postgres answers; Redis and dbadmin failures degrade, they do not fail."""
    res = await ready.check()
    if res.ready:
        return JSONResponse({"status": "ready"})
    body = {"status": "not_ready", "checks": res.checks}
    return JSONResponse(body, status_code=503, headers={"Retry-After": "5"})


_METRICS = spec("metrics", None, summary="Prometheus metrics (internal only)", auth=False)
_METRICS["responses"][200]["content"] = {"text/plain": {"schema": {"type": "string"}}}


@router.get("/metrics", **_METRICS)
async def metrics(
    principal: Annotated[Principal | None, Depends(get_optional_principal)],
) -> Response:
    s = get_settings()
    public = s.metrics_enabled_public
    if public is None:
        public = s.app_env != "prod"
    if not public and not (principal and allows(principal.roles, ("admin", "auditor"))):
        # Same answer as an unknown path, so an anonymous caller learns nothing.
        return JSONResponse({"error": {"code": "not_found", "message": "not found"}}, 404)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
