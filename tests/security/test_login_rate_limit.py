"""Brute-force guard on the unauthenticated login route: per IP and per username, fail closed."""

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from rag_platform.api import limits_deps
from rag_platform.api.app import create_app
from rag_platform.auth.users import DEV_PASSWORD
from rag_platform.domain.kv import MemoryKV
from rag_platform.settings import get_settings

URL = "/v1/auth/login"
USER = "viewer-bank-a"


@pytest.fixture(autouse=True)
def _small_limits(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("LOGIN_MAX_FAILURES_USER", "4")
    monkeypatch.setenv("LOGIN_MAX_FAILURES_IP", "6")
    get_settings.cache_clear()
    state = limits_deps.build_limits(MemoryKV())
    monkeypatch.setattr(limits_deps, "_state", lambda: state)
    yield
    monkeypatch.undo()
    get_settings.cache_clear()


def _client(ip: str) -> TestClient:
    return TestClient(create_app(), raise_server_exceptions=False, client=(ip, 5000))


def _bad(c: TestClient, user: str = USER) -> int:
    return c.post(URL, json={"username": user, "password": "wrong-password"}).status_code


def test_flood_of_bad_logins_gets_429_with_retry_after() -> None:
    c = _client("10.0.0.1")
    assert [_bad(c) for _ in range(4)] == [401] * 4
    r = c.post(URL, json={"username": USER, "password": "wrong-password"})
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    assert r.json()["error"]["code"] == "rate_limited"
    # a locked username refuses even the right password until the lockout ends
    ok = c.post(URL, json={"username": USER, "password": DEV_PASSWORD})
    assert ok.status_code == 429


def test_ip_bucket_locks_one_ip_across_usernames_and_spares_others() -> None:
    c = _client("10.0.0.2")
    for i in range(6):
        assert _bad(c, f"nobody{i}") == 401
    assert (
        c.post(URL, json={"username": "viewer-bank-b", "password": DEV_PASSWORD}).status_code == 429
    )
    other = _client("10.0.0.3")
    assert (
        other.post(URL, json={"username": "viewer-bank-b", "password": DEV_PASSWORD}).status_code
        == 200
    )


def test_other_users_failures_do_not_block_a_correct_login() -> None:
    attacker = _client("10.0.0.4")
    assert [_bad(attacker, "analyst-bank-a") for _ in range(4)] == [401] * 4
    assert _bad(attacker, "analyst-bank-a") == 429
    honest = _client("10.0.0.5")
    r = honest.post(URL, json={"username": USER, "password": DEV_PASSWORD})
    assert r.status_code == 200 and r.json()["access_token"]


def test_correct_password_below_the_limit_works_and_resets_the_user_count() -> None:
    c = _client("10.0.0.6")
    assert [_bad(c) for _ in range(3)] == [401] * 3
    assert c.post(URL, json={"username": USER, "password": DEV_PASSWORD}).status_code == 200
    assert [_bad(c) for _ in range(3)] == [401] * 3  # count restarted, not locked


def test_unknown_user_and_wrong_password_give_identical_bodies_and_lock_alike() -> None:
    c = _client("10.0.0.7")
    a = c.post(URL, json={"username": USER, "password": "wrong-password"})
    b = c.post(URL, json={"username": "no-such-user", "password": "wrong-password"})
    assert a.status_code == b.status_code == 401
    strip = lambda r: {k: v for k, v in r.json()["error"].items() if k != "request_id"}  # noqa: E731
    assert strip(a) == strip(b)
    for _ in range(3):
        _bad(c)
        _bad(c, "no-such-user")
    la = c.post(URL, json={"username": USER, "password": "wrong-password"})
    lb = c.post(URL, json={"username": "no-such-user", "password": "wrong-password"})
    assert la.status_code == lb.status_code == 429
    assert strip(la)["code"] == strip(lb)["code"] and strip(la)["message"] == strip(lb)["message"]


def test_logs_carry_hashes_never_the_username_or_password() -> None:
    from structlog.testing import capture_logs  # noqa: PLC0415

    c = _client("10.0.0.9")
    with capture_logs() as logs:
        for _ in range(5):
            _bad(c, "Secret.Name")
    text = repr(logs)
    assert "login_limited" in text and "Secret.Name" not in text and "wrong-password" not in text
    assert "10.0.0.9" not in text
