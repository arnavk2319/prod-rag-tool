"""Redis down, slow or garbled: the cache degrades to a miss, limits to a stricter in-process
bucket, idempotency to an in-process store. Never a 500, never an open door (limits stay on)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from structlog.testing import capture_logs

from rag_platform.domain.errors import Conflict, RateLimited
from rag_platform.domain.kv import MemoryKV, ResilientKV
from rag_platform.metrics import REDIS_UNAVAILABLE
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


class HungKV:
    """Accepts the call and never answers (a Redis that stalls after connect)."""

    def __init__(self) -> None:
        self.calls = 0

    async def get(self, key: str) -> str | None:
        self.calls += 1
        await asyncio.Event().wait()

    set = incrby = take = delete = get  # type: ignore[assignment]


class SwitchKV:
    """A shared MemoryKV that can be switched off to raise, like a Redis outage."""

    def __init__(self, inner: MemoryKV) -> None:
        self.inner, self.down = inner, False

    def __getattr__(self, name: str):  # noqa: ANN204
        op = getattr(self.inner, name)

        async def call(*a, **kw):  # noqa: ANN002, ANN003, ANN202
            if self.down:
                raise ConnectionRefusedError("redis down")
            return await op(*a, **kw)

        return call


async def test_hung_redis_is_abandoned_and_degrades_like_an_outage() -> None:
    hung = HungKV()
    kv = ResilientKV(hung, call_timeout_s=0.01)
    limits = _limits(kv, user_rpm=2, daily_token_cap=100)
    before = REDIS_UNAVAILABLE.labels(error="TimeoutError")._value.get()
    with capture_logs() as logs:
        assert await AnswerCache(kv, 60).get("k") is None  # miss, bounded by the timeout
    assert logs[0]["error"] == "TimeoutError"
    assert REDIS_UNAVAILABLE.labels(error="TimeoutError")._value.get() == before + 1
    assert kv.degraded and hung.calls == 1  # cooldown: no second hung call
    await limits.check_rate("t1", "u1")  # in-process bucket at half rate (1 token)
    with pytest.raises(RateLimited):
        await limits.check_rate("t1", "u1")
    await limits.add_tokens("t1", "u1", 50)  # halved cap
    with pytest.raises(RateLimited):
        await limits.check_token_cap("t1", "u1")
    fp = limits.fingerprint("c", "q")
    assert await limits.idem_begin("t1", "u1", "k", fp) is None
    await limits.idem_done("t1", "u1", "k", fp, {"id": "m"})
    assert await limits.idem_begin("t1", "u1", "k", fp) == {"id": "m"}
    assert hung.calls == 1


class Env:
    """Two API processes sharing one Redis, on one fake clock."""

    def __init__(self) -> None:
        self.clock = Clock()
        self.redis = SwitchKV(MemoryKV(self.clock))

    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=self.clock.t)

    def proc(self) -> RequestLimits:
        kv = ResilientKV(self.redis, cooldown_s=0, clock=self.clock)  # type: ignore[arg-type]
        return RequestLimits(
            kv, user_rpm=9, tenant_rpm=99, daily_token_cap=100, pending_lease_s=60, now=self.now
        )


async def test_live_inflight_request_is_never_double_executed() -> None:
    env = Env()
    a, b = env.proc(), env.proc()
    fp = a.fingerprint("c", "q")
    assert await a.idem_begin("t", "u", "k", fp) is None
    for who in (a, b):  # same process, other process: both see a live lease
        with pytest.raises(Conflict):
            await who.idem_begin("t", "u", "k", fp)
    env.clock.t = 59
    with pytest.raises(Conflict):
        await b.idem_begin("t", "u", "k", fp)
    await a.idem_done("t", "u", "k", fp, {"id": "m"})
    assert await b.idem_begin("t", "u", "k", fp) == {"id": "m"}


async def test_other_process_takes_over_only_after_the_lease_and_only_one_wins() -> None:
    env = Env()
    a, b, c = env.proc(), env.proc(), env.proc()
    fp = a.fingerprint("c", "q")
    assert await a.idem_begin("t", "u", "k", fp) is None  # a then dies
    env.clock.t = 61  # Redis TTL equals the lease, so stretch it to test the lease check itself
    key = next(k for k in env.redis.inner._data if k.startswith("idem:"))  # noqa: SLF001
    raw, _ = env.redis.inner._data[key]  # noqa: SLF001
    env.redis.inner._data[key] = (raw, 10_000)  # noqa: SLF001 - TTL outlives the lease (stuck key)
    assert await b.idem_begin("t", "u", "k", fp) is None  # lease expired: taken over
    with pytest.raises(Conflict):  # the new owner holds a live lease
        await c.idem_begin("t", "u", "k", fp)


async def test_takeover_has_a_single_winner_for_one_stale_reservation() -> None:
    env = Env()
    a, b, c = env.proc(), env.proc(), env.proc()
    fp = a.fingerprint("c", "q")
    await a.idem_begin("t", "u", "k", fp)
    key = next(k for k in env.redis.inner._data if k.startswith("idem:"))  # noqa: SLF001
    raw, _ = env.redis.inner._data[key]  # noqa: SLF001
    env.redis.inner._data[key] = (raw, 10_000)  # noqa: SLF001
    env.clock.t = 61
    stale = json.loads(raw)
    # both retriers read the same stale record, then race for the takeover lock
    assert await b._take_over(key, stale, fp) is True  # noqa: SLF001
    assert await c._take_over(key, stale, fp) is False  # noqa: SLF001


async def test_failure_during_outage_leaves_marker_but_retry_recovers_after() -> None:
    env = Env()
    a = env.proc()
    fp = a.fingerprint("c", "q")
    assert await a.idem_begin("t", "u", "k", fp) is None  # reserved in Redis
    env.redis.down = True
    await a.idem_abort("t", "u", "k")  # Redis unreachable: the pending marker stays
    env.redis.down = False
    assert await a.idem_begin("t", "u", "k", fp) is None  # no 409 until the TTL: recovered


async def test_completion_written_during_outage_is_replayed_not_rerun() -> None:
    env = Env()
    a = env.proc()
    fp = a.fingerprint("c", "q")
    assert await a.idem_begin("t", "u", "k", fp) is None
    env.redis.down = True
    await a.idem_done("t", "u", "k", fp, {"id": "m"})  # lands in the in-process store
    env.redis.down = False
    assert await a.idem_begin("t", "u", "k", fp) == {"id": "m"}


async def test_abort_does_not_delete_a_reservation_taken_over_by_another() -> None:
    env = Env()
    a, b = env.proc(), env.proc()
    fp = a.fingerprint("c", "q")
    await a.idem_begin("t", "u", "k", fp)
    key = next(k for k in env.redis.inner._data if k.startswith("idem:"))  # noqa: SLF001
    raw, _ = env.redis.inner._data[key]  # noqa: SLF001
    env.redis.inner._data[key] = (raw, 10_000)  # noqa: SLF001
    env.clock.t = 61
    assert await b.idem_begin("t", "u", "k", fp) is None  # b took over from slow a
    await a.idem_abort("t", "u", "k")  # a finally fails: must not free b's key
    with pytest.raises(Conflict):
        await env.proc().idem_begin("t", "u", "k", fp)


async def test_different_body_is_still_a_conflict_during_takeover_window() -> None:
    env = Env()
    a = env.proc()
    await a.idem_begin("t", "u", "k", a.fingerprint("c", "q1"))
    with pytest.raises(Conflict, match="different request body"):
        await env.proc().idem_begin("t", "u", "k", a.fingerprint("c", "q2"))


class GateKV:
    """A KV whose `set` blocks until released, to pause idem_done mid-write."""

    def __init__(self, inner: MemoryKV) -> None:
        self.inner = inner
        self.entered, self.release, self.block = asyncio.Event(), asyncio.Event(), False

    def __getattr__(self, name: str):  # noqa: ANN204
        op = getattr(self.inner, name)

        async def call(*a, **kw):  # noqa: ANN002, ANN003, ANN202
            if name == "set" and self.block and not kw.get("nx"):
                self.entered.set()
                await self.release.wait()
            return await op(*a, **kw)

        return call


async def test_retry_during_the_done_write_does_not_take_over_or_rerun() -> None:
    clock = Clock()
    gate = GateKV(MemoryKV(clock))
    kv = ResilientKV(gate, cooldown_s=0, call_timeout_s=5, clock=clock)  # type: ignore[arg-type]
    a = RequestLimits(kv, user_rpm=9, tenant_rpm=99, daily_token_cap=100)
    fp = a.fingerprint("c", "q")
    assert await a.idem_begin("t", "u", "k", fp) is None
    gate.block = True
    done = asyncio.create_task(a.idem_done("t", "u", "k", fp, {"id": "m"}))
    await gate.entered.wait()  # the done write is in flight, not yet stored
    with pytest.raises(Conflict):  # still in flight: no takeover, no second execution
        await a.idem_begin("t", "u", "k", fp)
    gate.release.set()
    await done
    assert await a.idem_begin("t", "u", "k", fp) == {"id": "m"}


async def test_outage_completion_then_different_body_is_a_conflict() -> None:
    env = Env()
    a = env.proc()
    fp = a.fingerprint("c", "q1")
    await a.idem_begin("t", "u", "k", fp)
    env.redis.down = True
    await a.idem_done("t", "u", "k", fp, {"id": "m"})
    env.redis.down = False
    with pytest.raises(Conflict, match="different request body"):
        await a.idem_begin("t", "u", "k", a.fingerprint("c", "q2"))
