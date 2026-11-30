"""T-030 admin path: the API calls the Console makes, against a real Postgres (TEST_DATABASE_URL).

Reuses the T-024 chat environment (real retrieval and trace writer, scripted MockProvider).
Covers: non-admin 403 on every admin call the UI makes, the kill switch changing the next chat
outcome, a commit that is refused is a 409 that leaves the live alias alone, and a rollback to
a version that is not the live parent is a 409. A successful commit and rollback with real
ingest are covered by tests/integration/test_rollback.py and test_version_gate_edge.py.
Skipped without TEST_DATABASE_URL.
"""

import json
from typing import Any

import psycopg
import pytest

from tests.api.test_chat_db import GOOD, VIEWER, Env, Q, dsn, env
from tests.auth_helpers import TENANT_A, bearer, lazy_bearer

__all__ = ["dsn", "env"]
pytestmark = pytest.mark.integration

ADMIN = lazy_bearer("admin", TENANT_A)

ADMIN_CALLS = [
    ("GET", "/v1/admin/index/versions", None),
    ("POST", "/v1/admin/index/versions/v1/commit", None),
    ("POST", "/v1/admin/index/versions/v1/rollback", None),
    ("GET", "/v1/admin/flags/generation_enabled", None),
    ("PUT", "/v1/admin/flags/generation_enabled", {"value": False}),
    ("GET", "/v1/admin/system/health", None),
]


@pytest.mark.parametrize("role", ["viewer", "analyst"])
@pytest.mark.parametrize(("method", "path", "body"), ADMIN_CALLS)
def test_non_admin_gets_403_on_every_admin_call(
    env: Env, role: str, method: str, path: str, body: object
) -> None:
    r = env.client.request(method, path, json=body, headers=bearer(role, TENANT_A))
    assert r.status_code == 403, r.text
    assert r.json()["error"]["code"] == "forbidden"


def test_viewer_can_still_list_own_traces(env: Env) -> None:
    env.script([GOOD])
    assert env.ask(env.chat()).status_code == 200
    r = env.client.get("/v1/traces", headers=VIEWER)
    assert r.status_code == 200 and r.json()["items"]
    assert "content" not in r.json()["items"][0] and "question" not in r.json()["items"][0]


def _flag(env: Env, value: bool) -> Any:
    url = "/v1/admin/flags/generation_enabled"
    return env.client.put(url, json={"value": value}, headers=ADMIN)


def test_kill_switch_changes_the_next_chat_outcome(env: Env) -> None:
    env.script([json.dumps({"answer": Q, "claims": [], "abstain": False}), GOOD])
    cid = env.chat()
    assert (
        env.client.put(
            "/v1/admin/flags/generation_enabled", json={"value": False}, headers=ADMIN
        ).status_code
        == 200
    )
    off = env.ask(cid).json()
    assert off["answer_status"] == "evidence_only" and off["served_model"] is None
    assert (
        env.client.put(
            "/v1/admin/flags/generation_enabled", json={"value": True}, headers=ADMIN
        ).status_code
        == 200
    )
    on = env.ask(cid).json()
    assert on["answer_status"] == "answered"


def _alias(dsn: str) -> str:
    with psycopg.connect(dsn) as c:
        row = c.execute("SELECT index_version FROM index_alias WHERE alias = 'live'").fetchone()
    assert row is not None
    return str(row[0])


def test_refused_commit_is_409_and_leaves_live_alone_and_wrong_rollback_is_409(env: Env) -> None:
    before = _alias(env.dsn)
    missing = env.client.post("/v1/admin/index/versions/nope/commit", headers=ADMIN)
    assert missing.status_code == 404
    wrong = env.client.post(f"/v1/admin/index/versions/{before}/rollback", headers=ADMIN)
    assert wrong.status_code == 409 and wrong.json()["error"]["code"] == "conflict"
    assert _alias(env.dsn) == before
    listed = env.client.get("/v1/admin/index/versions", headers=ADMIN).json()["items"]
    assert any(v["version"] == before and v["status"] == "committed" for v in listed)
