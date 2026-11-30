"""DELETE /v1/documents/{id} against a real Postgres (TEST_DATABASE_URL).

Reuses the scripted-provider environment of test_chat_db (no network, no paid API).
"""

import logging

import psycopg
import pytest

from tests.api.test_chat_db import GOOD, VIEWER, Env, Q, dsn, env  # noqa: F401
from tests.auth_helpers import TENANT_A, TENANT_B, lazy_bearer

# ruff: noqa: F811
pytestmark = pytest.mark.integration
ADMIN = lazy_bearer("admin", TENANT_A)
ADMIN_B = lazy_bearer("admin", TENANT_B)


def _sql(dsn: str, q: str, *args: object) -> list[tuple[object, ...]]:
    with psycopg.connect(dsn) as c:
        cur = c.execute(q, args)  # type: ignore[call-overload]
        return cur.fetchall() if cur.description else []


def _status(dsn: str, tenant: str, doc: str) -> object:
    return _sql(dsn, "SELECT status FROM documents WHERE tenant_id=%s AND doc_id=%s", tenant, doc)[
        0
    ][0]


def test_admin_deletes_document_audits_and_drops_raw(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    _sql(env.dsn, "INSERT INTO raw_objects (tenant_id, sha256, content, mime, size) "
         "VALUES (%s,'h-doc-meals',%s,'text/plain',3)", TENANT_A, b"abc")  # fmt: skip
    caplog.set_level(logging.DEBUG)
    r = env.client.delete("/v1/documents/doc-meals", headers=ADMIN)
    assert r.status_code == 200 and r.json() == {"id": "doc-meals", "status": "deleted"}
    assert _status(env.dsn, TENANT_A, "doc-meals") == "retired"
    assert _sql(env.dsn, "SELECT count(*) FROM raw_objects WHERE sha256='h-doc-meals'")[0][0] == 0
    audit = _sql(
        env.dsn,
        "SELECT action, target, detail FROM audit_log WHERE action = 'admin.document.delete'",
    )
    assert audit == [("admin.document.delete", "doc-meals", {})]
    assert "Title doc-meals" not in caplog.text
    assert env.client.get("/v1/documents/doc-meals", headers=ADMIN).status_code == 404


def test_viewer_cannot_delete(env: Env) -> None:
    assert env.client.delete("/v1/documents/doc-meals", headers=VIEWER).status_code == 403
    assert env.client.delete("/v1/documents/doc-meals").status_code == 401
    assert _status(env.dsn, TENANT_A, "doc-meals") == "active"


def test_other_tenant_and_unknown_give_identical_404_and_change_nothing(env: Env) -> None:
    bodies = []
    for headers, target in ((ADMIN_B, "doc-meals"), (ADMIN, "doc-nope"), (ADMIN, "doc-b")):
        r = env.client.delete(f"/v1/documents/{target}", headers=headers)
        assert r.status_code == 404, r.text
        b = r.json()
        b["error"].pop("request_id")
        bodies.append(b)
    assert bodies[0] == bodies[1] == bodies[2]
    assert _status(env.dsn, TENANT_A, "doc-meals") == "active"
    assert _status(env.dsn, TENANT_B, "doc-b") == "active"
    assert (
        _sql(env.dsn, "SELECT count(*) FROM audit_log WHERE action = 'admin.document.delete'")[0][0]
        == 0
    )


def test_double_delete_is_a_clean_404(env: Env) -> None:
    assert env.client.delete("/v1/documents/doc-meals", headers=ADMIN).status_code == 200
    r = env.client.delete("/v1/documents/doc-meals", headers=ADMIN)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
    n = _sql(env.dsn, "SELECT count(*) FROM audit_log WHERE action = 'admin.document.delete'")
    assert n[0][0] == 1


def test_chat_abstains_after_delete_even_when_the_answer_was_cached(env: Env) -> None:
    env.script([GOOD, GOOD])
    first = env.ask(env.chat()).json()
    assert (
        first["answer_status"] == "answered" and first["citations"][0]["document_id"] == "doc-meals"
    )
    assert env.client.delete("/v1/documents/doc-meals", headers=ADMIN).status_code == 200
    calls = len(env.provider.calls)
    again = env.ask(env.chat(), Q).json()  # same question: the cache entry cites a deleted doc
    assert again["answer_status"] == "abstained" and again["citations"] == []
    assert again["cache"] != "hit" and len(env.provider.calls) == calls


def test_other_tenants_documents_and_answers_unaffected(env: Env) -> None:
    assert env.client.delete("/v1/documents/doc-meals", headers=ADMIN).status_code == 200
    assert env.client.get("/v1/documents/doc-b", headers=ADMIN_B).status_code == 200
    assert _status(env.dsn, TENANT_B, "doc-b") == "active"


def test_chunk_route_and_trace_hide_a_deleted_document(env: Env) -> None:
    env.script([GOOD])
    first = env.ask(env.chat()).json()
    chunk = f"/v1/documents/doc-meals/chunks/{first['citations'][0]['chunk_id']}"
    assert env.client.get(chunk, headers=VIEWER).status_code == 200
    assert env.client.delete("/v1/documents/doc-meals", headers=ADMIN).status_code == 200
    gone = env.client.get(chunk, headers=VIEWER)
    unknown = env.client.get("/v1/documents/doc-meals/chunks/nope", headers=VIEWER)
    assert gone.status_code == 404 == unknown.status_code
    a, b = gone.json(), unknown.json()
    a["error"].pop("request_id"), b["error"].pop("request_id")
    assert a == b
    t = env.client.get(f"/v1/traces/{first['trace_id']}", headers=VIEWER).json()
    assert "doc-meals" not in str(t["retrieved"])
