"""Upload and ingest-status API (T-026) against a real Postgres (TEST_DATABASE_URL)."""

from collections.abc import Iterator

import pytest
from test_policy_tables import dsn

from tests.auth_helpers import TENANT_A, TENANT_B, bearer
from tests.upload_helpers import TEXT, Env, body, make_env

__all__ = ["dsn"]
pytestmark = pytest.mark.integration


@pytest.fixture
def env(dsn: str) -> Iterator[Env]:  # noqa: F811
    yield from make_env(dsn)


def _upload(env: Env, role: str = "analyst", tenant: str = TENANT_A, **kw: object):  # type: ignore[no-untyped-def]
    headers = {**bearer(role, tenant), **{k: str(v) for k, v in kw.items()}}
    return env.client.post("/v1/documents", json=body(), headers=headers)


def test_analyst_upload_returns_job_and_status_pages(env: Env) -> None:
    r = _upload(env)
    assert r.status_code == 202, r.text
    out = r.json()
    assert out["status"] == "received" and out["job_id"] and out["document_id"].startswith("doc-")
    a = bearer("analyst")
    job = env.client.get(f"/v1/jobs/{out['job_id']}", headers=a).json()
    assert job["state"] == "queued" and job["error"] is None
    doc = env.client.get(f"/v1/documents/{out['document_id']}", headers=a).json()
    assert doc["status"] == "received" and doc["acl_labels"] == ["internal"]
    assert len(env.queue._msgs) == 1


def test_viewer_cannot_upload_or_read_jobs(env: Env) -> None:
    assert _upload(env, "viewer").status_code == 403
    assert env.client.get("/v1/jobs/abc12345", headers=bearer("viewer")).status_code == 403
    assert env.count("ingest_jobs") == 0


def test_job_progress_and_quarantine_reason_are_shown(env: Env) -> None:
    out = _upload(env).json()
    env.sql("UPDATE ingest_jobs SET status = 'running'")
    a = bearer("analyst")
    assert env.client.get(f"/v1/jobs/{out['job_id']}", headers=a).json()["state"] == "running"
    assert (
        env.client.get(f"/v1/documents/{out['document_id']}", headers=a).json()["status"]
        == "parsing"
    )
    env.sql("UPDATE ingest_jobs SET status = 'quarantined'")
    env.sql(
        "INSERT INTO quarantine_items (item_id, tenant_id, job_id, raw_sha256, reason) "
        "SELECT 'q-1', tenant_id, job_id, raw_sha256, 'pii_density_high' FROM ingest_jobs"
    )
    doc = env.client.get(f"/v1/documents/{out['document_id']}", headers=a).json()
    assert doc["status"] == "quarantined" and doc["quarantine_reason"] == "pii_density_high"
    job = env.client.get(f"/v1/jobs/{out['job_id']}", headers=a).json()
    assert job["state"] == "failed" and job["error"] == "pii_density_high"
    assert TEXT.decode() not in str(doc) + str(job)


def test_idempotency_key_replays_and_rejects_other_body(env: Env) -> None:
    first = _upload(env, **{"Idempotency-Key": "k-1"})
    again = _upload(env, **{"Idempotency-Key": "k-1"})
    assert first.status_code == again.status_code == 202 and first.json() == again.json()
    assert len(env.queue._msgs) == 1
    other = env.client.post(
        "/v1/documents",
        json=body(b"different bytes entirely"),
        headers={**bearer("analyst"), "Idempotency-Key": "k-1"},
    )
    assert other.status_code == 409 and other.json()["error"]["code"] == "conflict"
    assert env.count("ingest_jobs") == 1


def test_idempotency_key_is_scoped_per_user(env: Env) -> None:
    a = _upload(env, **{"Idempotency-Key": "k-2"})
    other_user = env.client.post(
        "/v1/documents",
        json=body(b"another user's file"),
        headers={**bearer("analyst", name="analyst2"), "Idempotency-Key": "k-2"},
    )
    assert a.status_code == 202 and other_user.status_code == 202
    assert env.count("ingest_jobs") == 2


def test_same_bytes_without_key_still_one_job(env: Env) -> None:
    assert _upload(env).json()["job_id"] == _upload(env).json()["job_id"]
    assert env.count("ingest_jobs") == 1


def test_expired_idempotency_key_is_not_replayed(env: Env) -> None:
    _upload(env, **{"Idempotency-Key": "k-3"})
    env.sql("UPDATE idempotency_keys SET created_at = now() - interval '25 hours'")
    r = env.client.post(
        "/v1/documents",
        json=body(b"new content after expiry"),
        headers={**bearer("analyst"), "Idempotency-Key": "k-3"},
    )
    assert r.status_code == 202


@pytest.mark.parametrize("labels", [[], ["restricted-credit"], ["internal", "restricted-credit"]])
def test_labels_must_be_non_empty_and_within_uploader_labels(env: Env, labels: list[str]) -> None:
    r = env.client.post("/v1/documents", json=body(labels=labels), headers=bearer("analyst"))
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_failed"
    assert env.count("ingest_jobs") == 0 and env.queue._msgs == []


def test_status_filter_and_unknown_value(env: Env) -> None:
    done = _upload(env).json()
    env.client.post("/v1/documents", json=body(b"second doc body text"), headers=bearer("analyst"))
    env.sql("UPDATE ingest_jobs SET status = 'quarantined' WHERE job_id = %s", done["job_id"])
    a = bearer("analyst")
    q = env.client.get("/v1/documents?status=quarantined", headers=a).json()["items"]
    assert [d["id"] for d in q] == [done["document_id"]]
    rec = env.client.get("/v1/documents?status=received", headers=a).json()["items"]
    assert len(rec) == 1 and rec[0]["id"] != done["document_id"]
    bad = env.client.get("/v1/documents?status=bogus", headers=a)
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "validation_failed"


def _live(env: Env, tenant: str, doc: str, labels: str, hash_: str) -> None:
    env.sql(
        "INSERT INTO documents (doc_id, tenant_id, title, doc_hash, acl_labels) "
        "VALUES (%s, %s, 'T', %s, %s::text[])",
        doc, tenant, hash_, labels,
    )  # fmt: skip


def test_other_tenants_documents_are_never_listed_or_readable(env: Env) -> None:
    _live(env, TENANT_B, "doc-b", "{public}", "hb")
    _live(env, TENANT_A, "doc-a", "{public}", "ha")
    b_job = env.client.post(
        "/v1/documents", json=body(), headers=bearer("analyst", TENANT_B)
    ).json()
    for status in ("", "?status=live", "?status=received"):
        ids = [
            d["id"]
            for d in env.client.get(f"/v1/documents{status}", headers=bearer("admin")).json()[
                "items"
            ]
        ]
        assert "doc-b" not in ids and b_job["document_id"] not in ids
    for path in ("/v1/documents/doc-b", f"/v1/documents/{b_job['document_id']}",
                 f"/v1/jobs/{b_job['job_id']}"):  # fmt: skip
        assert env.client.get(path, headers=bearer("admin")).status_code == 404


def test_pending_documents_are_visible_to_uploader_and_admin_only(env: Env) -> None:
    out = _upload(env).json()  # analyst-bank-a
    path = f"/v1/documents/{out['document_id']}"
    assert env.client.get(path, headers=bearer("analyst")).status_code == 200
    assert env.client.get(path, headers=bearer("admin")).status_code == 200
    assert env.client.get(path, headers=bearer("analyst", name="analyst2")).status_code == 404
    assert env.client.get(path, headers=bearer("viewer")).status_code == 404
    listed = env.client.get("/v1/documents", headers=bearer("viewer")).json()["items"]
    assert listed == []
    jpath = f"/v1/jobs/{out['job_id']}"
    assert env.client.get(jpath, headers=bearer("analyst", name="analyst2")).status_code == 404


def test_live_documents_follow_label_subset(env: Env) -> None:
    _live(env, TENANT_A, "doc-pub", "{public}", "h1")
    _live(env, TENANT_A, "doc-int", "{internal}", "h2")
    _live(env, TENANT_A, "doc-none", "{}", "h3")
    ids = lambda role: {  # noqa: E731
        d["id"] for d in env.client.get("/v1/documents", headers=bearer(role)).json()["items"]
    }
    assert ids("viewer") == {"doc-pub"}
    assert ids("analyst") == {"doc-pub", "doc-int"}
    assert env.client.get("/v1/documents/doc-int", headers=bearer("viewer")).status_code == 404


def test_pagination_cursor(env: Env) -> None:
    for i in range(3):
        _live(env, TENANT_A, f"doc-{i}", "{public}", f"h{i}")
    a = bearer("viewer")
    p1 = env.client.get("/v1/documents?limit=2", headers=a).json()
    assert len(p1["items"]) == 2 and p1["next_cursor"]
    p2 = env.client.get(f"/v1/documents?limit=2&cursor={p1['next_cursor']}", headers=a).json()
    assert [d["id"] for d in p2["items"]] == ["doc-2"] and p2["next_cursor"] is None


async def test_quarantine_list_is_tenant_scoped_and_reason_only(env: Env) -> None:
    from rag_platform.adapters import sql_upload_access as access
    from rag_platform.adapters._pg import tx

    for t, k in ((TENANT_A, "qa"), (TENANT_B, "qb")):
        env.sql(
            "INSERT INTO quarantine_items (item_id, tenant_id, raw_sha256, reason) "
            "VALUES (%s, %s, %s, 'garbled_text')", k, t, "a" * 64,
        )  # fmt: skip
    async with tx(env.dsn, tenant_id=TENANT_A) as c:
        rows = await access.list_quarantine(c, TENANT_A, 10, None)
    assert [r["item_id"] for r in rows] == ["qa"]
    assert set(rows[0]) == {"item_id", "reason", "created_at", "doc_id"}


def test_same_bytes_from_another_user_is_a_conflict_but_admin_gets_ids(env: Env) -> None:
    first = _upload(env).json()
    other = env.client.post(
        "/v1/documents", json=body(), headers=bearer("analyst", name="analyst2")
    )
    assert other.status_code == 409 and other.json()["error"]["code"] == "conflict"
    admin = env.client.post("/v1/documents", json=body(), headers=bearer("admin"))
    assert admin.status_code == 202 and admin.json()["job_id"] == first["job_id"]
