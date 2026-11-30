"""DELETE /v1/chats/{id} against a real Postgres (TEST_DATABASE_URL): owner only, no oracle.

Reuses the scripted-provider environment of test_chat_db (no network, no paid API).
"""

import logging

import psycopg
import pytest

from tests.api.test_chat_db import GOOD, VIEWER, VIEWER2, Env, Q, dsn, env  # noqa: F401
from tests.auth_helpers import TENANT_B, lazy_bearer

# ruff: noqa: F811
pytestmark = pytest.mark.integration
OTHER_TENANT = lazy_bearer("viewer", TENANT_B)
MISSING = "c-" + "0" * 32


def _count(dsn: str, sql: str, cid: str) -> int:
    with psycopg.connect(dsn) as c:
        row = c.execute(sql, (cid,)).fetchone()
    assert row is not None
    return int(row[0])


def test_owner_deletes_chat_and_messages_cascade(env: Env) -> None:  # noqa: F811
    env.script([GOOD])
    cid = env.chat()
    m = env.ask(cid).json()
    r = env.client.delete(f"/v1/chats/{cid}", headers=VIEWER)
    assert r.status_code == 200 and r.json() == {"id": cid, "status": "deleted"}
    assert env.client.get(f"/v1/chats/{cid}", headers=VIEWER).status_code == 404
    assert _count(env.dsn, "SELECT count(*) FROM chat_messages WHERE session_id = %s", cid) == 0
    assert _count(env.dsn, "SELECT count(*) FROM chat_sessions WHERE session_id = %s", cid) == 0
    ids = [c["id"] for c in env.client.get("/v1/chats", headers=VIEWER).json()["items"]]
    assert cid not in ids
    # the trace is an audit record without chat text: it stays, but is no longer reachable by chat
    t = env.client.get(f"/v1/chats/{cid}/messages/{m['id']}/trace", headers=VIEWER)
    assert t.status_code == 404


def test_other_user_other_tenant_and_unknown_get_identical_404(env: Env) -> None:  # noqa: F811
    cid = env.chat()
    seen = []
    for headers, target in ((VIEWER2, cid), (OTHER_TENANT, cid), (VIEWER, MISSING)):
        r = env.client.delete(f"/v1/chats/{target}", headers=headers)
        assert r.status_code == 404, r.text
        body = r.json()
        body["error"].pop("request_id")
        seen.append(body)
    assert seen[0] == seen[1] == seen[2]
    # nothing was deleted by the failed attempts
    assert env.client.get(f"/v1/chats/{cid}", headers=VIEWER).status_code == 200


def test_delete_leaves_other_chats_alone_and_logs_no_ids_or_text(
    env: Env,
    caplog: pytest.LogCaptureFixture,  # noqa: F811
) -> None:
    env.script([GOOD])
    keep, gone = env.chat(), env.chat()
    env.ask(keep)
    with caplog.at_level(logging.DEBUG):
        assert env.client.delete(f"/v1/chats/{gone}", headers=VIEWER).status_code == 200
    assert env.client.get(f"/v1/chats/{keep}", headers=VIEWER).json()["messages"]
    assert Q not in caplog.text and "reimbursed" not in caplog.text
