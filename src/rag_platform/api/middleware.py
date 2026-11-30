"""Trace-id and request metrics middleware."""

import re
import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from rag_platform.api.errors import to_response
from rag_platform.api.schemas import base64_limit
from rag_platform.domain.errors import PayloadTooLarge
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.metrics import HTTP_LATENCY, HTTP_REQUESTS

TRACE_HEADER = "X-Trace-Id"
_VALID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")
_JSON_SLACK = 64 * 1024  # room for the other JSON fields around the base64 text


class BodyLimitMiddleware:
    """Refuse oversized request bodies before they are read, parsed or decoded.

    The cap is the base64 size of the max upload plus slack. A declared Content-Length over
    the cap is answered 413 at once; a chunked or undeclared body is counted as it streams and
    stops at the cap. The error body is the standard envelope with fixed text.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cap = base64_limit(get_ingest_settings().max_upload_bytes) + _JSON_SLACK
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None:
            try:
                too_big = int(declared) > cap
            except ValueError:
                too_big = False  # the server rejects a malformed length itself
            if too_big:
                await self._refuse(scope, receive, send)
                return
        seen = 0
        started = False
        refused = False

        async def counted() -> Message:
            nonlocal seen, refused
            if refused:
                return {"type": "http.disconnect"}
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > cap and not started:
                    # answer now; the app sees a disconnect and its own reply is dropped
                    refused = True
                    await self._refuse(scope, receive, send)
                    return {"type": "http.disconnect"}
            return msg

        async def tracked(msg: Message) -> None:
            nonlocal started
            if refused:
                return
            started = started or msg["type"] == "http.response.start"
            await send(msg)

        await self.app(scope, counted, tracked)

    @staticmethod
    async def _refuse(scope: Scope, receive: Receive, send: Send) -> None:
        await to_response(PayloadTooLarge("file_too_large"))(scope, receive, send)


class TraceMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        incoming = request.headers.get("X-Request-ID", "")
        if not _VALID.fullmatch(incoming):
            incoming = request.headers.get(TRACE_HEADER, "")
        trace_id = incoming if _VALID.fullmatch(incoming) else uuid.uuid4().hex
        request.state.trace_id = trace_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(trace_id=trace_id)
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
        finally:
            route = request.scope.get("route")
            path = getattr(route, "path", "unmatched")
            HTTP_REQUESTS.labels(request.method, path, str(status)).inc()
            HTTP_LATENCY.labels(request.method, path).observe(time.perf_counter() - start)
            structlog.get_logger().info("request", method=request.method, path=path, status=status)
            structlog.contextvars.clear_contextvars()
        response.headers[TRACE_HEADER] = trace_id
        response.headers["X-Request-ID"] = trace_id
        return response
