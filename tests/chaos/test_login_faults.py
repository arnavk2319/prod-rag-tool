"""Login brute-force guard while Redis is down: in-process buckets, stricter, never open."""

import pytest
from fastapi.testclient import TestClient

from rag_platform.api import limits_deps
from rag_platform.api.app import create_app
from rag_platform.settings import get_settings
from tests.chaos.test_kv_faults import ToxicKV


def test_redis_down_login_limits_are_stricter_not_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOGIN_MAX_FAILURES_USER", "4")
    get_settings.cache_clear()
    state = limits_deps.build_limits(ToxicKV(ConnectionRefusedError("redis down")))
    monkeypatch.setattr(limits_deps, "_state", lambda: state)
    c = TestClient(create_app(), raise_server_exceptions=False, client=("10.0.0.8", 5000))
    assert [
        c.post("/v1/auth/login", json={"username": "viewer-bank-a", "password": "x"}).status_code
        for _ in range(2)
    ] == [401] * 2  # user limit 4 halves to 2
    assert (
        c.post("/v1/auth/login", json={"username": "viewer-bank-a", "password": "x"}).status_code
        == 429
    )
    get_settings.cache_clear()
