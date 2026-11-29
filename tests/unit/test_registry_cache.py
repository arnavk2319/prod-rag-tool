"""T-028: PointerCache TTL, last known good, failure handling (fake clock, no database)."""

from rag_platform.services.registry import TTL_SECONDS, PointerCache


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class Fetcher:
    def __init__(self, value: dict[str, str]) -> None:
        self.value = value
        self.calls = 0
        self.fail = False

    async def __call__(self) -> dict[str, str]:
        self.calls += 1
        if self.fail:
            raise ConnectionError("db down")
        return dict(self.value)


def make() -> tuple[PointerCache, Fetcher, Clock]:
    f, c = Fetcher({"rag-answer": "3"}), Clock()
    return PointerCache(f, clock=c), f, c


def test_default_ttl_is_15_seconds() -> None:
    assert TTL_SECONDS == 15.0


async def test_cached_within_ttl_and_refreshed_after() -> None:
    cache, f, c = make()
    assert await cache.get("rag-answer") == "3"
    f.value = {"rag-answer": "4"}
    c.t += 14.9
    assert await cache.get("rag-answer") == "3"
    assert f.calls == 1
    c.t += 0.2
    assert await cache.get("rag-answer") == "4"
    assert f.calls == 2


async def test_unknown_name_is_none() -> None:
    cache, _, _ = make()
    assert await cache.get("nope") is None


async def test_failure_keeps_last_known_good_and_never_raises() -> None:
    cache, f, c = make()
    assert await cache.get("rag-answer") == "3"
    f.fail = True
    c.t += 16
    assert await cache.get("rag-answer") == "3"
    c.t += 16
    assert await cache.get("rag-answer") == "3"


async def test_first_fetch_failure_returns_none() -> None:
    cache, f, _ = make()
    f.fail = True
    assert await cache.get("rag-answer") is None


async def test_failure_restarts_ttl_so_db_is_not_hit_per_request() -> None:
    cache, f, c = make()
    await cache.get("rag-answer")
    f.fail = True
    c.t += 16
    await cache.get("rag-answer")
    calls = f.calls
    for _ in range(5):
        c.t += 1
        await cache.get("rag-answer")
    assert f.calls == calls
    c.t += 15
    await cache.get("rag-answer")
    assert f.calls == calls + 1


async def test_recovers_after_failure() -> None:
    cache, f, c = make()
    await cache.get("rag-answer")
    f.fail = True
    c.t += 16
    await cache.get("rag-answer")
    f.fail = False
    f.value = {"rag-answer": "9"}
    c.t += 16
    assert await cache.get("rag-answer") == "9"
