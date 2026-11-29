"""T-025 Idempotency-Key on message post (upload is covered in tests/api/test_upload.py)."""
# ruff: noqa: F811

import pytest
from limits_helpers import DownKV, install
from test_policy_tables import dsn  # noqa: F401
from tests.api.test_chat_db import GOOD, VIEWER2, Env, Q, env  # noqa: F401
from tests.auth_helpers import TENANT_A, bearer

pytestmark = pytest.mark.integration


def _post(env: Env, cid: str, body: str, key: str, headers: dict[str, str] | None = None):  # type: ignore[no-untyped-def]
    h = {**(headers or bearer("viewer", TENANT_A)), "Idempotency-Key": key}
    return env.client.post(f"/v1/chats/{cid}/messages", json={"content": body}, headers=h)


def test_same_key_and_body_replays_the_stored_response(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, ttl=0)
    env.script([GOOD, GOOD])
    cid = env.chat()
    first = _post(env, cid, Q, "k-msg-1")
    again = _post(env, cid, Q, "k-msg-1")
    assert first.status_code == again.status_code == 200
    assert again.json() == first.json()
    assert len(env.provider.calls) == 1  # one model call
    chat = env.client.get(f"/v1/chats/{cid}", headers=bearer("viewer", TENANT_A)).json()
    assert len(chat["messages"]) == 1  # one stored exchange


def test_same_key_with_another_body_is_409(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, ttl=0)
    env.script([GOOD, GOOD])
    cid = env.chat()
    assert _post(env, cid, Q, "k-msg-2").status_code == 200
    r = _post(env, cid, "What about receipts?", "k-msg-2")
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"


def test_keys_are_scoped_per_user(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, ttl=0)
    env.script([GOOD, GOOD])
    a = _post(env, env.chat(), Q, "k-msg-3")
    b = _post(env, env.chat(VIEWER2), Q, "k-msg-3", VIEWER2)
    assert a.status_code == b.status_code == 200 and a.json()["id"] != b.json()["id"]


def test_a_failed_request_releases_its_key(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, ttl=0)
    env.script([GOOD])
    cid = env.chat()
    assert _post(env, cid, "bad\x00input", "k-msg-4").status_code == 422
    assert _post(env, cid, "bad\x00input", "k-msg-4").status_code == 422  # not a 409
    assert _post(env, cid, Q, "k-msg-4").status_code == 200  # released, so a new body is fine


def test_replay_works_with_redis_down(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, primary=DownKV(), ttl=0)  # type: ignore[arg-type]
    env.script([GOOD, GOOD])
    cid = env.chat()
    first = _post(env, cid, Q, "k-msg-5")
    assert first.status_code == 200
    assert _post(env, cid, Q, "k-msg-5").json() == first.json()
    assert len(env.provider.calls) == 1
