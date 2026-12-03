"""Request-reply for privileged DB work over Redis (ADR-0010).

Client (API, ingest worker): refuse fast with 503 when no `dbadmin` heartbeat or Redis is down,
push a signed job on a stream, wait a bounded time on a per-job reply list (504 on no reply).
Server (`dbadmin`): read the stream, drop anything unsigned, expired, replayed or off the
allow-list, run the fixed handler, push a signed reply. Redis is not trusted for integrity.
"""

import asyncio
import math
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError, ResponseError

from rag_platform.domain.errors import (
    AppError,
    Conflict,
    NotFound,
    UpstreamTimeout,
    UpstreamUnavailable,
    ValidationFailed,
)
from rag_platform.domain.privileged_ops import (
    PrivilegedReply,
    PrivilegedRequest,
    Rejected,
    new_request,
    open_reply,
    reply_envelope,
    validate_request,
)

log = structlog.get_logger(__name__)
STREAM = "admin.jobs"
GROUP = "dbadmin"
ALIVE_KEY = "admin.dbadmin.alive"
ALIVE_TTL_S = 15
BEAT_EVERY_S = 5
REPLY_TTL_S = 60
SEEN_TTL_S = 120
RETRY_AFTER_S = 5
Handler = Callable[[PrivilegedRequest], Awaitable[dict[str, Any]]]
_BY_CODE: dict[str, type[AppError]] = {
    "not_found": NotFound,
    "conflict": Conflict,
    "validation_failed": ValidationFailed,
    "dependency_unavailable": UpstreamUnavailable,
}


def _reply_key(job_id: str) -> str:
    return f"admin.reply.{job_id}"


class PrivilegedClient:
    def __init__(
        self,
        redis: Redis,
        key: str,
        *,
        timeout_s: float = 20.0,
        actor: str = "api",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._r = redis
        self._key = key
        self._timeout = timeout_s
        self._actor = actor
        self._clock = clock

    async def ensure_available(self) -> None:
        """503 when the channel cannot work (no key, no `dbadmin` heartbeat, Redis down).

        Callers that create state before the first RPC check this first so a dead `dbadmin`
        leaves nothing half-created."""
        if not self._key:
            raise UpstreamUnavailable("privileged channel is not configured")
        try:
            alive = await self._r.exists(ALIVE_KEY)
        except (RedisError, OSError) as e:
            raise UpstreamUnavailable("redis unavailable", retry_after=RETRY_AFTER_S) from e
        if not alive:
            raise UpstreamUnavailable("privileged worker is not running", retry_after=RETRY_AFTER_S)

    async def call(
        self,
        op: str,
        *,
        tenant_id: str = "platform",
        index_version: str | None = None,
        keep: int | None = None,
    ) -> dict[str, Any]:
        if not self._key:
            raise UpstreamUnavailable("privileged channel is not configured")
        req, raw = new_request(
            self._key, op, actor=self._actor, tenant_id=tenant_id, now=int(self._clock()),
            index_version=index_version, keep=keep,
        )  # fmt: skip
        try:
            if not await self._r.exists(ALIVE_KEY):
                raise UpstreamUnavailable(
                    "privileged worker is not running", retry_after=RETRY_AFTER_S
                )
            await self._r.xadd(STREAM, {"msg": raw}, maxlen=1000, approximate=True)
            got = await self._r.blpop(
                [_reply_key(req.job_id)], timeout=max(1, math.ceil(self._timeout))
            )
        except (RedisError, OSError) as e:
            raise UpstreamUnavailable("redis unavailable", retry_after=RETRY_AFTER_S) from e
        if got is None:
            raise UpstreamTimeout("privileged worker did not reply in time")
        try:
            reply = open_reply(self._key, str(got[1]), req.job_id)
        except Rejected as e:
            log.warning("privileged_reply_rejected", reason=str(e))
            raise UpstreamUnavailable("invalid reply from privileged worker") from e
        if reply.ok:
            return reply.result or {}
        raise _BY_CODE[reply.code or "dependency_unavailable"]("privileged operation refused")


class PrivilegedServer:
    def __init__(
        self,
        redis: Redis,
        key: str,
        handlers: Mapping[str, Handler],
        *,
        consumer: str = "dbadmin-1",
        handler_timeout_s: float = 25.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._r = redis
        self._key = key
        self._handlers = handlers
        self._consumer = consumer
        self._handler_timeout = handler_timeout_s
        self._clock = clock
        self._ready = False
        self._failing = False

    @property
    def failing(self) -> bool:
        """True while the consume loop cannot read the stream (surfaced as no heartbeat)."""
        return self._failing

    async def beat(self) -> None:
        if self._failing:  # stuck: let the key expire so readiness and callers see it at once
            return
        await self._r.set(ALIVE_KEY, "1", ex=ALIVE_TTL_S)

    async def _ensure_group(self) -> None:
        if self._ready:
            return
        try:
            await self._r.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        self._ready = True

    async def run_once(self, block_ms: int = 2000) -> bool:
        await self._ensure_group()
        try:
            got: Any = await self._r.xreadgroup(
                GROUP, self._consumer, {STREAM: ">"}, count=1, block=block_ms
            )
        except (RedisError, OSError):
            # A Redis restart drops the stream and group; the cached flag would keep us reading
            # a group that no longer exists (NOGROUP) forever. Recreate it on the next pass.
            self._ready = False
            raise
        if not got:
            return False
        for _stream, messages in got:
            for message_id, fields in messages:
                try:
                    await self._handle(str(fields.get("msg", "")))
                finally:
                    await self._r.xack(STREAM, GROUP, message_id)
        return True

    async def _handle(self, raw: str) -> None:
        try:
            req = validate_request(self._key, raw, now=int(self._clock()))
        except Rejected as e:
            log.warning("privileged_job_dropped", reason=str(e))
            return
        if not await self._r.set(f"admin.seen.{req.job_id}", "1", nx=True, ex=SEEN_TTL_S):
            log.warning("privileged_job_dropped", reason="replay", job_id=req.job_id)
            return
        try:
            result = await asyncio.wait_for(self._handlers[req.op](req), self._handler_timeout)
            reply = PrivilegedReply(job_id=req.job_id, ok=True, result=result)
        except TimeoutError:
            log.error("privileged_op_timeout", op=req.op, job_id=req.job_id)
            reply = PrivilegedReply(job_id=req.job_id, ok=False, code="dependency_unavailable")
        except AppError as e:
            code = e.code if e.code in _BY_CODE else "dependency_unavailable"
            reply = PrivilegedReply(job_id=req.job_id, ok=False, code=code)
        except Exception:  # noqa: BLE001 - never leak a stack trace to the requester
            log.exception("privileged_op_failed", op=req.op, job_id=req.job_id)
            reply = PrivilegedReply(job_id=req.job_id, ok=False, code="dependency_unavailable")
        key = _reply_key(req.job_id)
        await self._r.rpush(key, reply_envelope(self._key, reply))
        await self._r.expire(key, REPLY_TTL_S)
        log.info("privileged_op", op=req.op, job_id=req.job_id, ok=reply.ok, actor=req.actor)

    async def run(self, stop: asyncio.Event) -> None:
        async def heartbeat() -> None:
            while not stop.is_set():
                try:
                    await self.beat()
                except (RedisError, OSError):
                    log.warning("privileged_heartbeat_failed")
                await asyncio.sleep(BEAT_EVERY_S)

        task = asyncio.create_task(heartbeat())
        backoff = 1.0
        try:
            while not stop.is_set():
                try:
                    await self.run_once()
                    backoff = 1.0
                    self._failing = False
                except (RedisError, OSError) as e:
                    self._ready = False
                    self._failing = True
                    log.warning("privileged_consume_failed", error_type=type(e).__name__)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30.0)
        finally:
            task.cancel()
