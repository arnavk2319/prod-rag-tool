"""T-025 rate limits and the daily token cap through the chat route."""
# ruff: noqa: F811

import pytest
import structlog
from limits_helpers import DownKV, install
from test_policy_tables import dsn  # noqa: F401
from tests.api.test_chat_db import GOOD, Env, Q, env  # noqa: F401
from tests.auth_helpers import TENANT_A, bearer

pytestmark = pytest.mark.integration


def test_user_rate_limit_returns_429_with_retry_after(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, user_rpm=2, ttl=0)
    env.script([GOOD] * 5)
    cid = env.chat()
    assert env.ask(cid).status_code == 200 and env.ask(cid).status_code == 200
    r = env.ask(cid)
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) >= 1
    err = r.json()["error"]
    assert err["code"] == "rate_limited" and err["details"]["reason"] == "user_rate"
    other = bearer("viewer", TENANT_A, "viewer2-bank-a")  # another user is unaffected
    assert env.ask(env.chat(other), headers=other).status_code == 200


def test_tenant_rate_limit(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch, tenant_rpm=2, ttl=0)
    env.script([GOOD] * 5)
    other = bearer("viewer", TENANT_A, "viewer2-bank-a")
    assert env.ask(env.chat()).status_code == 200
    assert env.ask(env.chat(other), headers=other).status_code == 200
    r = env.ask(env.chat())
    assert r.status_code == 429 and r.json()["error"]["details"]["reason"] == "tenant_rate"


def test_token_cap_blocks_before_any_model_call(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, cap=10, ttl=0)
    env.script([GOOD] * 3)
    assert env.ask(env.chat()).status_code == 200  # the first answer spends more than 10 tokens
    calls = len(env.provider.calls)
    r = env.ask(env.chat())
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1
    assert r.json()["error"]["details"]["reason"] == "token_cap"
    assert len(env.provider.calls) == calls


def test_redis_stopped_applies_a_stricter_in_process_limit(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, primary=DownKV(), user_rpm=4, ttl=0)  # type: ignore[arg-type]
    env.script([GOOD] * 6)
    codes = [env.ask(env.chat()).status_code for _ in range(4)]
    assert codes == [200, 200, 429, 429]  # half of 4 per minute, never a 500


def test_limit_logs_carry_no_prompt_or_raw_user_id(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch, user_rpm=1, ttl=0)
    env.script([GOOD] * 3)
    cid = env.chat()
    env.ask(cid)
    with structlog.testing.capture_logs() as logs:
        assert env.ask(cid).status_code == 429
    text = repr([e for e in logs if e.get("event") == "request_limited"])
    assert "request_limited" in text and "reimbursed" not in text and Q not in text
    assert "u-viewer-bank-a" not in text
