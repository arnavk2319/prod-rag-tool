"""Unversioned ops probes."""

from typing import Annotated

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from rag_platform.api.ready_deps import get_readiness
from rag_platform.api.routes._common import spec
from rag_platform.api.schemas import HealthStatus, NotReady
from rag_platform.services.readiness import Readiness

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
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
