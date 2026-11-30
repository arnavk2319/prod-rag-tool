"""A deleted document is not brought back by a non-admin re-upload, however often it is tried."""

import pytest
from test_policy_tables import dsn

from tests.api.test_upload_retired import retire_after_upload
from tests.auth_helpers import bearer
from tests.upload_helpers import Env, body, make_env

__all__ = ["dsn"]
pytestmark = pytest.mark.integration


@pytest.fixture
def env(dsn: str):  # type: ignore[no-untyped-def]  # noqa: F811
    yield from make_env(dsn)


def test_repeated_analyst_reuploads_never_reactivate_or_requeue(env: Env) -> None:
    out = retire_after_upload(env)
    for _ in range(3):
        r = env.client.post("/v1/documents", json=body(), headers=bearer("analyst"))
        assert r.status_code == 409
    assert env.sql("SELECT status FROM documents WHERE doc_id = %s", out["document_id"]) == [
        ("retired",)
    ]
    assert env.queue._msgs == [] and env.count("raw_objects") == 0
