"""T-025 units: bucket maths, key scoping, degraded mode, idempotency state (no network)."""

from datetime import UTC, datetime

import pytest

from rag_platform.domain.errors import Conflict, RateLimited
from rag_platform.domain.kv import MemoryKV, ResilientKV
from rag_platform.services.answer_cache import AnswerCache, cache_key
from rag_platform.services.request_limits import RequestLimits


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class Down:
    async def _boom(self, *a: object, **k: object) -> None:
        raise ConnectionError("down")

    get = set = delete = incrby = take = _boom  # type: ignore[assignment]


async def test_bucket_refills_and_reports_retry_after() -> None:
    c = Clock()
    kv = MemoryKV(c)
    assert [(await kv.take("k", 2, 60))[0] for _ in range(3)] == [True, True, False]
    allowed, wait = await kv.take("k", 2, 60)
    assert not allowed and wait == 1
    c.t += 1.0
    assert (await kv.take("k", 2, 60))[0] is True


async def test_set_nx_and_ttl() -> None:
    c = Clock()
    kv = MemoryKV(c)
    assert await kv.set("a", "1", 10, nx=True) and not await kv.set("a", "2", 10, nx=True)
    c.t += 11
    assert await kv.get("a") is None and await kv.set("a", "3", 10, nx=True)


_BASE = ("t1", ["viewer"], ["public"], "v1", "p1", "c1", "How much?")


@pytest.mark.parametrize(
    "change",
    [
        {0: "t2"}, {1: ["viewer", "analyst"]}, {2: ["public", "internal"]}, {3: "v2"},
        {4: "p2"}, {5: "c2"}, {6: "Another question"},
    ],
)  # fmt: skip
def test_every_key_part_changes_the_key(change: dict[int, object]) -> None:
    args = list(_BASE)
    for i, v in change.items():
        args[i] = v
    assert cache_key(*args) != cache_key(*_BASE)  # type: ignore[arg-type]


def test_key_ignores_order_case_and_spacing() -> None:
    a = cache_key("t", ["b", "a"], ["y", "x"], "v", "p", "c", "Hello   World")
    assert a == cache_key("t", ["a", "b"], ["x", "y"], "v", "p", "c", " hello world ")


async def test_cache_roundtrip_ttl_zero_and_down() -> None:
    kv = ResilientKV(MemoryKV())
    cache = AnswerCache(kv, 60)
    assert await cache.get("k") is None
    await cache.put("k", {"a": 1})
    assert await cache.get("k") == {"a": 1}
    off = AnswerCache(kv, 0)
    await off.put("z", {"a": 1})
    assert await off.get("z") is None
    dead = AnswerCache(ResilientKV(Down()), 60)  # type: ignore[arg-type]
    await dead.put("k", {"a": 1})
    assert await dead.get("k") is None  # a miss, never an error


async def test_resilient_kv_skips_redis_during_cooldown() -> None:
    c = Clock()
    kv = ResilientKV(Down(), cooldown_s=10, clock=c)  # type: ignore[arg-type]
    assert await kv.try_primary(lambda r: r.get("k")) == (False, None)
    assert kv.degraded
    c.t += 11
    assert not kv.degraded


def _limits(kv: ResilientKV, **kw: int) -> RequestLimits:
    args = {"user_rpm": 100, "tenant_rpm": 100, "daily_token_cap": 100} | kw
    return RequestLimits(kv, now=lambda: datetime(2026, 1, 1, 23, 0, tzinfo=UTC), **args)


async def test_token_cap_accumulates_and_retry_after_is_until_midnight() -> None:
    lim = _limits(ResilientKV(MemoryKV()))
    await lim.check_token_cap("t", "u")
    await lim.add_tokens("t", "u", 100)
    with pytest.raises(RateLimited) as e:
        await lim.check_token_cap("t", "u")
    assert e.value.retry_after == 3600 and e.value.details == {"reason": "token_cap"}
    await lim.check_token_cap("t", "other")  # per user


async def test_token_cap_fails_closed_with_redis_down() -> None:
    lim = _limits(ResilientKV(Down()))  # type: ignore[arg-type]
    await lim.add_tokens("t", "u", 100)
    with pytest.raises(RateLimited):
        await lim.check_token_cap("t", "u")


async def test_idempotency_states() -> None:
    lim = _limits(ResilientKV(MemoryKV()))
    fp = lim.fingerprint("c", "q")
    assert await lim.idem_begin("t", "u", "k", fp) is None
    with pytest.raises(Conflict):  # same request still running
        await lim.idem_begin("t", "u", "k", fp)
    await lim.idem_done("t", "u", "k", fp, {"id": "m1"})
    assert await lim.idem_begin("t", "u", "k", fp) == {"id": "m1"}
    with pytest.raises(Conflict):
        await lim.idem_begin("t", "u", "k", lim.fingerprint("c", "other"))
    assert await lim.idem_begin("t", "u2", "k", fp) is None  # scoped per user
    await lim.idem_abort("t", "u2", "k")
    assert await lim.idem_begin("t", "u2", "k", fp) is None
