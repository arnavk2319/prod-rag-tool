"""RedisKV against a real Redis (TEST_REDIS_URL); skipped without it. Also a refused connection."""

import os
import uuid

import pytest

from rag_platform.adapters.kv import RedisKV
from rag_platform.domain.kv import ResilientKV
from rag_platform.services.request_limits import RequestLimits

pytestmark = pytest.mark.integration


@pytest.fixture
async def kv() -> RedisKV:
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not set")
    k = RedisKV.from_url(url, timeout_s=1.0)
    try:
        await k.get("ping")
    except Exception:  # noqa: BLE001
        pytest.skip("TEST_REDIS_URL unreachable")
    return k


async def test_lua_bucket_limits_and_reports_wait(kv: RedisKV) -> None:
    key = f"test:{uuid.uuid4().hex}"
    got = [await kv.take(key, 3, 60) for _ in range(4)]
    assert [g[0] for g in got] == [True, True, True, False]
    assert got[3][1] >= 1


async def test_set_nx_incrby_and_delete(kv: RedisKV) -> None:
    k = f"test:{uuid.uuid4().hex}"
    assert await kv.set(k, "a", 30, nx=True) and not await kv.set(k, "b", 30, nx=True)
    assert await kv.get(k) == "a"
    await kv.delete(k)
    assert await kv.get(k) is None
    assert await kv.incrby(k, 5, 30) == 5 and await kv.incrby(k, 7, 30) == 12


async def test_limits_over_real_redis_and_after_it_stops(kv: RedisKV) -> None:
    t = f"t-{uuid.uuid4().hex}"
    lim = RequestLimits(ResilientKV(kv), user_rpm=2, tenant_rpm=100, daily_token_cap=50)
    await lim.check_rate(t, "u")
    await lim.check_rate(t, "u")
    with pytest.raises(Exception, match="too many"):
        await lim.check_rate(t, "u")
    # Redis "stopped": a client pointed at a closed port degrades to the stricter local limit
    dead = RedisKV.from_url("redis://127.0.0.1:1/0", timeout_s=0.2)
    lim2 = RequestLimits(ResilientKV(dead), user_rpm=4, tenant_rpm=100, daily_token_cap=50)
    await lim2.check_rate(t, "u")
    await lim2.check_rate(t, "u")
    with pytest.raises(Exception, match="too many"):
        await lim2.check_rate(t, "u")


async def test_unreachable_redis_is_bounded_and_never_raises() -> None:
    import time  # noqa: PLC0415

    from rag_platform.services.answer_cache import AnswerCache  # noqa: PLC0415

    dead = ResilientKV(RedisKV.from_url("redis://127.0.0.1:1/0", timeout_s=0.2), cooldown_s=30)
    lim = RequestLimits(dead, user_rpm=20, tenant_rpm=100, daily_token_cap=1000)
    cache = AnswerCache(dead, 60)
    t = time.perf_counter()
    for _ in range(10):
        await lim.check_rate("t", "u")
        await lim.check_token_cap("t", "u")
        await lim.add_tokens("t", "u", 5)
        assert await cache.get("k") is None
    assert await lim.idem_begin("t", "u", "k", "fp") is None  # in-process store
    assert time.perf_counter() - t < 2.0  # one failed call, then the cooldown skips Redis
    assert dead.degraded
