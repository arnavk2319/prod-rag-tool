"""Chat renamed under unusual conditions: deleted first, retried, bad input after a good rename."""

import psycopg
import pytest

from tests.api.test_chat_db import VIEWER, Env, dsn, env  # noqa: F401

# ruff: noqa: F811
pytestmark = pytest.mark.integration


def _title(env: Env, cid: str) -> str | None:
    with psycopg.connect(env.dsn) as c:
        row = c.execute("SELECT title FROM chat_sessions WHERE session_id = %s", (cid,)).fetchone()
    return row[0] if row else None  # type: ignore[no-any-return]


def _patch(env: Env, cid: str, title: str) -> int:
    return env.client.patch(f"/v1/chats/{cid}", json={"title": title}, headers=VIEWER).status_code


def test_rename_after_delete_is_a_clean_404(env: Env) -> None:  # noqa: F811
    cid = env.chat()
    assert env.client.delete(f"/v1/chats/{cid}", headers=VIEWER).status_code == 200
    r = env.client.patch(f"/v1/chats/{cid}", json={"title": "late"}, headers=VIEWER)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_rename_to_the_same_title_twice_is_a_retry_safe_noop(env: Env) -> None:  # noqa: F811
    cid = env.chat()
    first = env.client.patch(f"/v1/chats/{cid}", json={"title": "Same"}, headers=VIEWER)
    again = env.client.patch(f"/v1/chats/{cid}", json={"title": "Same"}, headers=VIEWER)
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json() and _title(env, cid) == "Same"


def test_a_refused_title_after_a_good_one_leaves_the_good_one(env: Env) -> None:  # noqa: F811
    cid = env.chat()
    assert _patch(env, cid, "Good") == 200
    for bad in ("‮", "  ", "x" * 500):
        assert _patch(env, cid, bad) == 422
    assert _title(env, cid) == "Good"
    # the pooled connection was not left in a failed transaction
    assert env.client.get(f"/v1/chats/{cid}", headers=VIEWER).json()["title"] == "Good"
