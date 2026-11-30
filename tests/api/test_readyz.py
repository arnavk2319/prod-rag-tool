"""GET /readyz: Postgres decides readiness; Redis and dbadmin only degrade; nothing leaks."""

import asyncio

import httpx
import pytest
from prometheus_client import REGISTRY

from rag_platform.api.app import create_app
from rag_platform.api.ready_deps import get_readiness
from rag_platform.services.readiness import Check, Readiness

SENTINEL = "db-sentinel-host.internal:5432 postgresql://rag_svc:s3cret@10.9.8.7/rag v16.4"


async def _ok() -> None:
    return None


async def _boom() -> None:
    raise OSError(f"could not connect to {SENTINEL}")


async def _hang() -> None:
    await asyncio.sleep(30)


def _client(
    pg: Check = _ok, redis: Check = _ok, dbadmin: Check = _ok, **kw: float
) -> tuple[httpx.AsyncClient, Readiness]:
    app = create_app()
    r = Readiness({"postgres": pg, "redis": redis, "dbadmin": dbadmin}, **kw)
    app.dependency_overrides[get_readiness] = lambda: r
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t"), r


async def test_all_up_is_ready() -> None:
    c, _ = _client()
    resp = await c.get("/readyz")
    assert resp.status_code == 200 and resp.json() == {"status": "ready"}


@pytest.mark.parametrize("down", ["redis", "dbadmin"])
async def test_degraded_dependency_does_not_fail_readiness(down: str) -> None:
    c, _ = _client(**{down: _boom})
    resp = await c.get("/readyz")
    assert resp.status_code == 200 and resp.json() == {"status": "ready"}


async def test_postgres_down_is_503_with_fixed_shape() -> None:
    c, _ = _client(pg=_boom, redis=_boom, dbadmin=_boom)
    resp = await c.get("/readyz")
    assert resp.status_code == 503
    assert resp.headers["Retry-After"] == "5"
    assert resp.json() == {
        "status": "not_ready",
        "checks": {"postgres": "fail", "redis": "fail", "dbadmin": "fail"},
    }
    for needle in ("sentinel", "s3cret", "10.9.8.7", "v16", "OSError", "Traceback"):
        assert needle not in resp.text


async def test_postgres_down_redis_up_reports_per_dependency() -> None:
    c, _ = _client(pg=_boom)
    body = (await c.get("/readyz")).json()
    assert body["checks"] == {"postgres": "fail", "redis": "ok", "dbadmin": "ok"}


async def test_hung_dependency_is_bounded_by_timeout() -> None:
    c, _ = _client(pg=_hang, timeout_s=0.1)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    resp = await c.get("/readyz")
    assert resp.status_code == 503 and loop.time() - t0 < 1.0


async def test_unauthenticated_and_never_rate_limited() -> None:
    c, _ = _client(ttl_s=0)
    for _i in range(200):  # far above any per-user bucket
        assert (await c.get("/readyz")).status_code == 200


async def test_repeated_probes_hit_dependencies_once_per_ttl() -> None:
    calls = 0

    async def pg() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)

    c, _ = _client(pg=pg, ttl_s=60)
    rs = await asyncio.gather(*(c.get("/readyz") for _ in range(50)))
    assert {r.status_code for r in rs} == {200} and calls == 1


async def test_cache_expires_after_ttl() -> None:
    now = [0.0]
    calls = 0

    async def pg() -> None:
        nonlocal calls
        calls += 1

    r = Readiness({"postgres": pg, "redis": _ok, "dbadmin": _ok}, ttl_s=2, clock=lambda: now[0])
    await r.check()
    await r.check()
    now[0] = 3.0
    await r.check()
    assert calls == 2


async def test_metric_labels_are_bounded_and_logs_carry_no_internals(
    capsys: pytest.CaptureFixture[str],
) -> None:
    c, _ = _client(pg=_boom, ttl_s=0)
    await c.get("/readyz")
    assert REGISTRY.get_sample_value(
        "rag_readiness_checks_total", {"dependency": "postgres", "result": "fail"}
    )
    out = capsys.readouterr()
    assert "sentinel" not in out.out + out.err and "s3cret" not in out.out + out.err
    assert (await c.get("/readyz")).json() == {
        "status": "not_ready",
        "checks": {"postgres": "fail", "redis": "ok", "dbadmin": "ok"},
    }


async def test_healthz_stays_dependency_free() -> None:
    c, _ = _client(pg=_boom)
    resp = await c.get("/healthz")
    assert resp.status_code == 200 and resp.json() == {"status": "ok"}


async def test_two_apps_do_not_share_the_readiness_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[Readiness] = []

    def fake_build() -> Readiness:
        r = Readiness({"postgres": _ok, "redis": _ok, "dbadmin": _ok}, ttl_s=60)
        built.append(r)
        return r

    monkeypatch.setattr("rag_platform.api.ready_deps.build_readiness", fake_build)
    a, b = create_app(), create_app()
    for app in (a, b, a):
        c = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        assert (await c.get("/readyz")).status_code == 200
    assert len(built) == 2 and built[0] is not built[1]
    assert a.state.readiness is built[0] and b.state.readiness is built[1]
