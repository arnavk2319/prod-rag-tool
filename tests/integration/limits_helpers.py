"""Shared helpers for the cache, rate-limit and idempotency route tests."""

import pytest

from rag_platform.api import limits_deps
from rag_platform.domain.kv import KV, MemoryKV, ResilientKV
from rag_platform.services.answer_cache import AnswerCache
from rag_platform.services.request_limits import RequestLimits


class DownKV:
    """A Redis that is stopped: every call fails like a refused connection."""

    def __init__(self) -> None:
        self.calls = 0

    async def _boom(self, *a: object, **k: object) -> None:
        self.calls += 1
        raise ConnectionError("redis stopped")

    get = set = delete = incrby = take = _boom  # type: ignore[assignment]


def install(
    monkeypatch: pytest.MonkeyPatch,
    *,
    primary: KV | None = None,
    user_rpm: int = 1000,
    tenant_rpm: int = 1000,
    cap: int = 10_000_000,
    ttl: int = 300,
) -> tuple[RequestLimits, AnswerCache, ResilientKV]:
    kv = ResilientKV(primary if primary is not None else MemoryKV(), cooldown_s=60)
    limits = RequestLimits(kv, user_rpm=user_rpm, tenant_rpm=tenant_rpm, daily_token_cap=cap)
    cache = AnswerCache(kv, ttl)
    monkeypatch.setattr(limits_deps, "_state", lambda: (limits, cache))
    return limits, cache, kv
