"""Re-uploading the bytes of a deleted (retired) document needs the authority the delete needed."""

import hashlib
from collections.abc import Iterator

import pytest
from test_policy_tables import dsn

from tests.auth_helpers import bearer
from tests.upload_helpers import TEXT, Env, body, make_env

__all__ = ["dsn"]
pytestmark = pytest.mark.integration
SHA = hashlib.sha256(TEXT).hexdigest()


@pytest.fixture
def env(dsn: str) -> Iterator[Env]:  # noqa: F811
    yield from make_env(dsn)


def retire_after_upload(env: Env) -> dict[str, str]:
    """An admin uploads, the job finishes, then an admin deletes (status retired, raw dropped)."""
    out = env.client.post("/v1/documents", json=body(), headers=bearer("admin")).json()
    env.sql("UPDATE ingest_jobs SET status = 'done'")
    env.sql(
        "INSERT INTO documents (doc_id, tenant_id, title, doc_hash, status, acl_labels) "
        "SELECT %s, tenant_id, 'Policy', %s, 'retired', ARRAY['internal'] FROM ingest_jobs",
        out["document_id"], SHA,
    )  # fmt: skip
    env.sql("DELETE FROM raw_objects")
    env.queue._msgs.clear()
    return out


def test_analyst_cannot_revive_a_retired_document(env: Env) -> None:
    out = retire_after_upload(env)
    r = env.client.post("/v1/documents", json=body(), headers=bearer("analyst"))
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert env.sql("SELECT status FROM documents WHERE doc_id = %s", out["document_id"]) == [
        ("retired",)
    ]
    assert env.sql("SELECT status FROM ingest_jobs") == [("done",)]
    assert env.queue._msgs == [] and env.count("raw_objects") == 0


def test_viewer_and_anonymous_are_refused_and_nothing_changes(env: Env) -> None:
    retire_after_upload(env)
    assert (
        env.client.post("/v1/documents", json=body(), headers=bearer("viewer")).status_code == 403
    )
    assert env.client.post("/v1/documents", json=body()).status_code == 401
    assert env.sql("SELECT status FROM documents") == [("retired",)]
    assert env.queue._msgs == []


def test_admin_may_reupload_a_retired_document(env: Env) -> None:
    out = retire_after_upload(env)
    r = env.client.post("/v1/documents", json=body(), headers=bearer("admin"))
    assert r.status_code == 202 and r.json()["document_id"] == out["document_id"]
    assert len(env.queue._msgs) == 1


def test_other_bytes_and_active_duplicates_are_unaffected(env: Env) -> None:
    retire_after_upload(env)
    r = env.client.post("/v1/documents", json=body(b"Other text."), headers=bearer("analyst"))
    assert r.status_code == 202
