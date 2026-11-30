"""Retired documents in the other readers, operator parity and re-upload (real Postgres)."""

import psycopg
import pytest
from ingest_helpers import TENANT, make_stack, q
from retrieval_helpers import TODAY, Doc, seed, service
from test_ingest_pipeline import _ingest
from test_retired_filter import A_TEXT, STAFF, Q, _docrow, dsn, retire  # noqa: F401

from rag_platform.adapters import sql_access, sql_upload_access
from rag_platform.adapters._pg import tx
from rag_platform.adapters.sql_document_repository import SqlDocumentRepository

# ruff: noqa: F811
pytestmark = pytest.mark.integration
LABELS = ["staff"]


async def _chunk(dsn: str) -> object:
    async with tx(dsn, role="rag_app", tenant_id="t1") as c:
        return await sql_access.get_chunk(c, "t1", LABELS, "doc-a", "c-pa")


async def _readable(dsn: str) -> dict[str, str]:
    async with tx(dsn, role="rag_app", tenant_id="t1") as c:
        return await sql_access.readable_chunk_docs(c, "t1", LABELS, "v1", ["c-pa"])


async def test_chunk_and_trace_readers_hide_a_retired_document(dsn: str) -> None:
    seed(dsn, [Doc("pa", A_TEXT, doc_id="doc-a")])
    _docrow(dsn, "t1", "doc-a")
    assert await _chunk(dsn) is not None and await _readable(dsn) == {"c-pa": "doc-a"}
    retire(dsn, "t1", "doc-a")
    assert await _chunk(dsn) is None
    assert await _readable(dsn) == {}


async def test_reupload_of_a_retired_document_reactivates_it_and_old_chunks_reappear(
    dsn: str,
) -> None:
    seed(dsn, [Doc("pa", A_TEXT, doc_id="doc-a")])
    _docrow(dsn, "t1", "doc-a")
    retire(dsn, "t1", "doc-a")
    svc, _ = service(dsn)
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert not r.passages
    doc, outcome = await SqlDocumentRepository(dsn).register("t1", "h-t1-doc-a", "doc-a", "t")
    assert outcome == "reactivated" and doc.status == "active"
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert [p.parent_id for p in r.passages] == ["pa"]  # live index still holds it until reindex


async def test_route_retire_and_pipeline_delete_leave_the_same_state(dsn: str) -> None:
    s = make_stack(dsn)
    await _ingest(s, "a.txt", "alpha")
    await _ingest(s, "b.txt", "bravo")
    ids = {t: str(q(dsn, "SELECT doc_id FROM documents WHERE title=%s", (t,))[0][0])
           for t in ("a.txt", "b.txt")}  # fmt: skip
    await s.pipeline.delete_document(TENANT, ids["a.txt"])
    async with tx(dsn, role="rag_app", tenant_id=TENANT) as c:
        assert await sql_upload_access.retire_document(c, TENANT, ids["b.txt"]) == 1
    rows = q(dsn, "SELECT title, status FROM documents ORDER BY title")
    assert rows == [("a.txt", "retired"), ("b.txt", "retired")]
    assert q(dsn, "SELECT count(*) FROM raw_objects")[0][0] == 0
    with psycopg.connect(dsn) as c:
        assert c.execute("SELECT 1").fetchone() == (1,)
