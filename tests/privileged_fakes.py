"""In-memory stand-in for the few Redis calls the privileged channel uses (no network)."""

import asyncio
from typing import Any

from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError


class FakeRedis:
    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.stream: list[tuple[str, dict[str, str]]] = []
        self.pending: list[int] = []  # indexes not yet read by the group
        self.acked: list[str] = []
        self.group = False
        self.down = False

    def _check(self) -> None:
        if self.down:
            raise RedisConnectionError("redis down")

    async def exists(self, key: str) -> int:
        self._check()
        return int(key in self.kv)

    async def set(self, key: str, value: str, nx: bool = False, ex: int | None = None) -> bool:
        self._check()
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def xadd(self, name: str, fields: dict[str, str], **_: Any) -> str:
        self._check()
        self.stream.append((f"{len(self.stream)}-0", fields))
        self.pending.append(len(self.stream) - 1)
        return self.stream[-1][0]

    async def blpop(
        self,
        keys: list[str],
        timeout: float = 0,  # noqa: ASYNC109
    ) -> tuple[str, str] | None:
        self._check()
        for _ in range(20):  # a short poll stands in for the blocking wait
            for k in keys:
                if self.lists.get(k):
                    return k, self.lists[k].pop(0)
            await asyncio.sleep(0.001)
        return None

    async def rpush(self, key: str, value: str) -> int:
        self._check()
        self.lists.setdefault(key, []).append(value)
        return len(self.lists[key])

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def xgroup_create(self, *_: Any, **__: Any) -> None:
        if self.group:
            raise ResponseError("BUSYGROUP Consumer Group name already exists")
        self.group = True

    async def xreadgroup(self, *_: Any, **__: Any) -> list[Any]:
        self._check()
        if not self.pending:
            return []
        i = self.pending.pop(0)
        mid, fields = self.stream[i]
        return [["admin.jobs", [(mid, fields)]]]

    async def xack(self, _s: str, _g: str, mid: str) -> int:
        self.acked.append(mid)
        return 1

    def inject(self, raw: str) -> None:
        """Put a message on the stream the way an attacker with Redis access could."""
        self.stream.append((f"{len(self.stream)}-0", {"msg": raw}))
        self.pending.append(len(self.stream) - 1)
