"""Chat deleted while a client still holds its id: double delete, replayed key, new question."""

import pytest

from tests.api.test_chat_db import GOOD, VIEWER, Env, Q, dsn, env  # noqa: F401

pytestmark = pytest.mark.integration


def test_double_delete_is_a_clean_404(env: Env) -> None:  # noqa: F811
    cid = env.chat()
    assert env.client.delete(f"/v1/chats/{cid}", headers=VIEWER).status_code == 200
    r = env.client.delete(f"/v1/chats/{cid}", headers=VIEWER)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_cache_and_idempotency_hold_nothing_chat_specific(env: Env) -> None:  # noqa: F811
    env.script([GOOD])
    cid = env.chat()
    h = {**VIEWER, "Idempotency-Key": "del-key-0001"}
    first = env.client.post(f"/v1/chats/{cid}/messages", json={"content": Q}, headers=h)
    assert first.status_code == 200 and first.json()["cache"] == "miss"
    assert env.client.delete(f"/v1/chats/{cid}", headers=VIEWER).status_code == 200
    # a retry with the same key cannot replay into the deleted chat
    retry = env.client.post(f"/v1/chats/{cid}/messages", json={"content": Q}, headers=h)
    assert retry.status_code == 404
    # the cached answer is keyed without a chat id: a new chat gets it, with no stale reference
    cid2 = env.chat()
    again = env.ask(cid2)
    assert again.status_code == 200 and again.json()["cache"] == "hit"
    assert again.json()["chat_id"] == cid2
