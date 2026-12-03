"""FastAPI application factory."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from rag_platform.adapters._pg import close_pools, open_pool
from rag_platform.adapters.embedders import warm_up
from rag_platform.api.errors import install_error_handlers
from rag_platform.api.middleware import BodyLimitMiddleware, TraceMiddleware
from rag_platform.api.routes import all_routers
from rag_platform.auth.boot_guard import assert_safe_to_boot
from rag_platform.domain.errors import EmbedderUnavailable
from rag_platform.logging_setup import configure_logging
from rag_platform.settings import get_settings


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    """Open the app connection pool (ADR-0011) for the process; close it on shutdown."""
    settings = get_settings()
    await open_pool(settings.database_url, bounded=True)
    try:
        await warm_up(settings)  # real mode: load models from cache before /readyz can pass
    except EmbedderUnavailable:
        # fail closed: /readyz reports `embedder: fail`, chat answers retrieval_unavailable
        structlog.get_logger(__name__).error("embedder_warmup_failed")
    try:
        yield
    finally:
        await close_pools()


def create_app() -> FastAPI:
    settings = get_settings()
    assert_safe_to_boot(settings)  # prod refuses fake provider and default secrets
    configure_logging(settings.log_level)
    # Interactive docs and the schema are for dev and CI only; prod serves none of them.
    prod = settings.app_env == "prod"
    app = FastAPI(
        docs_url=None if prod else "/docs",
        redoc_url=None if prod else "/redoc",
        openapi_url=None if prod else "/openapi.json",
        title="rag-platform",
        version="1.1.0",
        separate_input_output_schemas=False,
        lifespan=lifespan,
    )
    install_error_handlers(app)
    # added first so it sits inside TraceMiddleware: a 413 still carries the trace id
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(TraceMiddleware)

    for router in all_routers():
        app.include_router(router)
    return app


app = create_app()
