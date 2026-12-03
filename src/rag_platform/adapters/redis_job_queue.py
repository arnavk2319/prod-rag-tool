"""JobQueue over a Redis stream and consumer group (redis-py asyncio, already a pinned dep).

Delivery is at-least-once: a message stays in the group's pending list until `ack`. A worker
that dies mid-job leaves it pending; another `claim` takes it over with XAUTOCLAIM once it has
been idle for `min_idle_ms`. Exactly-once effect comes from idempotent job state in Postgres.
"""

from typing import Any, cast

import structlog
from pydantic import ValidationError
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError
from redis.exceptions import TimeoutError as RedisTimeoutError

from rag_platform.services.ingest.jobs import IngestJob, QueuedJob

_log = structlog.get_logger(__name__)
_FIELD = "job"
# The socket read timeout must exceed the XREADGROUP block time, or every idle poll fails.
SOCKET_TIMEOUT_S = 60.0


class RedisJobQueue:
    def __init__(self, client: Redis, *, stream: str, group: str) -> None:
        self._r = client
        self._stream = stream
        self._group = group
        self._ready = False

    @classmethod
    def from_url(
        cls, url: str, *, stream: str, group: str, socket_timeout_s: float = SOCKET_TIMEOUT_S
    ) -> "RedisJobQueue":
        client = Redis.from_url(url, decode_responses=True, socket_timeout=socket_timeout_s)
        return cls(client, stream=stream, group=group)

    async def _ensure_group(self) -> None:
        if self._ready:
            return
        try:
            await self._r.xgroup_create(self._stream, self._group, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise
        self._ready = True

    async def publish(self, job: IngestJob) -> str:
        await self._ensure_group()
        try:
            return str(await self._r.xadd(self._stream, {_FIELD: job.model_dump_json()}))
        except (RedisConnectionError, OSError):
            self._ready = False  # Redis may come back empty (no persistence): re-check the group
            raise

    def _parse(self, message_id: str, fields: dict[str, Any]) -> QueuedJob | None:
        try:
            return QueuedJob(message_id, IngestJob.model_validate_json(fields[_FIELD]))
        except (KeyError, ValidationError):
            _log.warning("ingest_message_invalid", message_id=message_id)
            return None

    async def claim(
        self, consumer: str, *, block_ms: int = 0, min_idle_ms: int = 60_000
    ) -> QueuedJob | None:
        """Next job. A Redis restart without persistence loses the stream and its group: on
        NOGROUP the group is recreated (MKSTREAM, idempotent) and the read retried once; a lost
        connection forgets the cached group so the next call re-checks it."""
        await self._ensure_group()
        try:
            return await self._claim(consumer, block_ms, min_idle_ms)
        except ResponseError as e:
            if "NOGROUP" not in str(e):
                raise
            _log.warning("ingest_group_recreated", error_type=type(e).__name__)
            self._ready = False
            await self._ensure_group()
            return await self._claim(consumer, block_ms, min_idle_ms)
        except (RedisConnectionError, OSError):
            self._ready = False
            raise

    async def _claim(self, consumer: str, block_ms: int, min_idle_ms: int) -> QueuedJob | None:
        while True:
            _next, claimed, *_ = await self._r.xautoclaim(
                self._stream, self._group, consumer, min_idle_time=min_idle_ms, start_id="0-0",
                count=1,
            )  # fmt: skip
            if claimed:
                mid, fields = claimed[0]
            else:
                try:
                    got = await self._r.xreadgroup(
                        self._group, consumer, {self._stream: ">"}, count=1,
                        block=block_ms or None,
                    )  # fmt: skip
                except RedisTimeoutError:
                    return None  # a blocking read that waited out its time: queue is idle
                if not got:
                    return None
                entries = cast("list[tuple[str, dict[str, Any]]]", cast("list[Any]", got)[0][1])
                mid, fields = entries[0]
            parsed = self._parse(mid, fields)
            if parsed is not None:
                return parsed
            await self._r.xack(self._stream, self._group, mid)  # poison message: drop, never loop

    async def ack(self, message_id: str) -> None:
        await self._r.xack(self._stream, self._group, message_id)
