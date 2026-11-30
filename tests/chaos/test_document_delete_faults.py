"""Document deleted while clients still hold its id, a cached answer or an older index version."""

import psycopg
import pytest

from tests.api.test_chat_db import GOOD, Env, Q, dsn, env  # noqa: F401
from tests.auth_helpers import TENANT_A, lazy_bearer

# ruff: noqa: F811
pytestmark = pytest.mark.integration
ADMIN = lazy_bearer("admin", TENANT_A)


def test_double_delete_is_a_clean_404_and_changes_nothing(env: Env) -> None:
    assert env.client.delete("/v1/documents/doc-meals", headers=ADMIN).status_code == 200
    r = env.client.delete("/v1/documents/doc-meals", headers=ADMIN)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def test_cached_answer_citing_a_deleted_document_is_not_served(env: Env) -> None:
    env.script([GOOD])
    assert env.ask(env.chat()).json()["cache"] == "miss"
    assert env.client.delete("/v1/documents/doc-meals", headers=ADMIN).status_code == 200
    again = env.ask(env.chat(), Q).json()
    assert again["cache"] != "hit" and again["citations"] == []


def test_older_version_rollback_still_hides_a_deleted_document(env: Env) -> None:
    with psycopg.connect(env.dsn) as c:  # an older version still holds the chunk text
        c.execute("INSERT INTO index_versions (index_version, embedding_model, chunker_version, "
                  "status) SELECT 'v0', embedding_model, chunker_version, 'committed' "
                  "FROM index_versions WHERE index_version='v1'")  # fmt: skip
    assert env.client.delete("/v1/documents/doc-meals", headers=ADMIN).status_code == 200
    with psycopg.connect(env.dsn) as c:
        row = c.execute("SELECT count(*) FROM chunks WHERE doc_id='doc-meals'").fetchone()
    assert row is not None and row[0] == 1  # the text is retained; retrieval is what hides it
    env.script([GOOD])
    assert env.ask(env.chat(), Q).json()["answer_status"] == "abstained"
