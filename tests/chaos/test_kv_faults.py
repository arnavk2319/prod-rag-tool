"""Redis down, slow or garbled: the cache degrades to a miss, limits to a stricter in-process
bucket, idempotency to an in-process store. Never a 500, never an open door (limits stay on)."""

import json

import pytest
from structlog.testing import capture_logs

from rag_platform.domain.errors import RateLimited
from rag_platform.domain.kv import MemoryKV, ResilientKV
from rag_platform.services.answer_cache import AnswerCache
from rag_platform.services.request_limits import RequestLimits
from tests.chaos.conftest import Delta


class ToxicKV:
    """A KV whose every call raises `exc` (refused, reset, timeout) and counts the attempts."""

    def __init__(self, exc: Exception) -> None:
        self.exc, self.calls = exc, 0

    async def get(self, key: str) -> str | None:
        self.calls += 1
        raise self.exc

    set = incrby = take = delete = get  # type: ignore[assignment]


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


def _limits(kv: ResilientKV, **kw: int) -> RequestLimits:
    args = {"user_rpm": 4, "tenant_rpm": 100, "daily_token_cap": 100} | kw
    return RequestLimits(kv, **args)


DOWN = [ConnectionRefusedError("redis down"), ConnectionResetError("reset"), TimeoutError("slow")]


@pytest.mark.parametrize("exc", DOWN, ids=["refused", "reset", "timeout"])
async def test_redis_down_cache_is_a_miss_and_put_is_silent(exc: Exception) -> None:
    miss = Delta("rag_cache_total", layer="answer", result="miss")
    cache = AnswerCache(ResilientKV(ToxicKV(exc)), ttl_s=60)
    assert await cache.get("ans:k") is None  # a miss, not an error
    await cache.put("ans:k", {"content": "x"})  # no raise
    assert await cache.get("ans:k") is None  # nothing was cached anywhere
    assert miss.value == 2


async def test_redis_down_is_skipped_during_cooldown_then_retried_and_recovers() -> None:
    clock, bad, good = Clock(), ToxicKV(ConnectionRefusedError()), MemoryKV()
    kv = ResilientKV(bad, cooldown_s=10, clock=clock)
    cache = AnswerCache(kv, ttl_s=60)
    await cache.get("k")
    await cache.get("k")
    assert bad.calls == 1 and kv.degraded  # one failed call, then the cooldown skips Redis
    kv._primary = good  # noqa: SLF001  Redis comes back
    assert await cache.get("k") is None and kv.degraded  # still inside the cooldown
    clock.t += 11
    await cache.put("k", {"content": "x"})
    assert await cache.get("k") == {"content": "x"} and not kv.degraded


async def test_garbled_cache_entry_is_a_miss() -> None:
    kv = MemoryKV()
    await kv.set("k", "{not json", 60)
    assert await AnswerCache(ResilientKV(kv), 60).get("k") is None


async def test_redis_down_rate_limit_falls_back_to_half_rate_and_still_rejects() -> None:
    rej = Delta("rag_limit_rejected_total", reason="user_rate")
    kv = ResilientKV(ToxicKV(ConnectionRefusedError()))
    limits = _limits(kv, user_rpm=4)  # in-process capacity: 4 // 2 = 2
    await limits.check_rate("t1", "u1")
    await limits.check_rate("t1", "u1")
    with capture_logs() as logs, pytest.raises(RateLimited) as e:
        await limits.check_rate("t1", "u1")
    assert e.value.details == {"reason": "user_rate"} and (e.value.retry_after or 0) >= 1
    assert rej.value == 1
    (rec,) = [x for x in logs if x["event"] == "request_limited"]
    assert rec["degraded"] is True and "u1" not in repr(rec)  # hashed user id only


async def test_redis_down_rate_limit_is_per_user_not_global() -> None:
    limits = _limits(ResilientKV(ToxicKV(TimeoutError())), user_rpm=2)
    await limits.check_rate("t1", "u1")
    await limits.check_rate("t1", "u2")  # another user has its own bucket


async def test_redis_down_token_cap_uses_a_halved_in_process_counter() -> None:
    limits = _limits(ResilientKV(ToxicKV(ConnectionRefusedError())), daily_token_cap=100)
    await limits.check_token_cap("t1", "u1")
    await limits.add_tokens("t1", "u1", 50)
    with pytest.raises(RateLimited) as e:  # 50 >= 100 // 2: stricter, never open
        await limits.check_token_cap("t1", "u1")
    assert e.value.details == {"reason": "token_cap"}


async def test_redis_down_idempotency_replays_in_process() -> None:
    limits = _limits(ResilientKV(ToxicKV(ConnectionRefusedError())))
    fp = limits.fingerprint("chat", "q")
    assert await limits.idem_begin("t1", "u1", "key-1", fp) is None
    await limits.idem_done("t1", "u1", "key-1", fp, {"id": "m1"})
    assert await limits.idem_begin("t1", "u1", "key-1", fp) == {"id": "m1"}


async def test_redis_down_idempotency_abort_frees_the_key() -> None:
    limits = _limits(ResilientKV(ToxicKV(ConnectionRefusedError())))
    fp = limits.fingerprint("chat", "q")
    await limits.idem_begin("t1", "u1", "key-2", fp)
    await limits.idem_abort("t1", "u1", "key-2")
    assert await limits.idem_begin("t1", "u1", "key-2", fp) is None


async def test_redis_failure_log_has_error_class_only() -> None:
    kv = ResilientKV(ToxicKV(ConnectionRefusedError("redis://:s3cret@cache:6379")))
    with capture_logs() as logs:
        await AnswerCache(kv, 60).get("k")
    assert "s3cret" not in json.dumps(logs, default=str)
    assert logs[0]["error"] == "ConnectionRefusedError"


async def test_token_cap_rolls_over_at_the_day_boundary_with_an_injected_clock() -> None:
    from datetime import UTC, datetime  # noqa: PLC0415

    now = [datetime(2026, 1, 1, 23, 59, tzinfo=UTC)]
    kv = ResilientKV(ToxicKV(ConnectionRefusedError()))
    limits = RequestLimits(kv, user_rpm=10, tenant_rpm=10, daily_token_cap=100, now=lambda: now[0])
    await limits.add_tokens("t1", "u1", 60)
    with pytest.raises(RateLimited) as e:
        await limits.check_token_cap("t1", "u1")
    assert e.value.retry_after == 60  # seconds until midnight
    now[0] = datetime(2026, 1, 2, 0, 0, 1, tzinfo=UTC)
    await limits.check_token_cap("t1", "u1")  # a new day, a new counter
