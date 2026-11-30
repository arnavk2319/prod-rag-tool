"""Staged versions built from the same live base: every upload can still become live.

Regression for the 409 "the live version moved" dead end: two uploads staged back to back share
one parent, so after the first commit the second was stale and could never be committed.
"""

import psycopg
import pytest
from index_version_helpers import make_service
from ingest_helpers import make_stack, q, text_for

from rag_platform.adapters import sql_upload_access
from rag_platform.adapters._pg import tx
from rag_platform.domain.errors import Conflict
from rag_platform.services.index_versions import GateFailed, StaleVersion
from rag_platform.services.ingest.jobs import index_version_for

pytestmark = pytest.mark.integration
LIVE_DOCS = (
    "SELECT DISTINCT tenant_id, doc_id FROM chunks WHERE index_version = "
    "(SELECT index_version FROM index_alias WHERE alias = 'live') ORDER BY 1, 2"
)


def _stack(dsn: str):  # type: ignore[no-untyped-def]
    s = make_stack(dsn)
    s.pipeline._base_version = s.writer.live_version  # the live alias, as in production
    return s


async def _upload_and_stage(s, name: str, tag: str, tenant: str = "t1") -> str:  # type: ignore[no-untyped-def]
    sub = await s.upload(name, text_for(tag), tenant=tenant)
    await s.run_all()
    return index_version_for(sub.job_id)


async def _doc_statuses(dsn: str, tenant: str) -> dict[str, str]:
    async with tx(dsn, role="rag_app", tenant_id=tenant) as c:
        rows = await sql_upload_access.list_documents(
            c, tenant, "u1", ["staff"], admin=True, status=None, after=None, limit=50
        )
    return {r["doc_id"]: r["status"] for r in rows}


async def test_second_staged_version_is_stale_then_rebases_and_both_documents_are_live(
    dsn: str,
) -> None:
    s = _stack(dsn)
    svc = make_service(s)
    v1 = await _upload_and_stage(s, "a.txt", "alpha")
    v2 = await _upload_and_stage(s, "b.txt", "bravo")  # staged on the same (empty) live base
    await svc.commit(v1)
    with pytest.raises(StaleVersion) as exc:
        await svc.commit(v2)
    assert isinstance(exc.value, Conflict)  # still a 409 for callers that do not rebase
    statuses = await _doc_statuses(dsn, "t1")
    assert sorted(statuses.values()) == ["indexing", "live"]  # b is staged, never `live`
    v2b = await s.pipeline.rebase(v2)
    assert v2b == f"{v2}-r1"
    await svc.commit(v2b)
    assert len(q(dsn, LIVE_DOCS)) == 2
    assert set((await _doc_statuses(dsn, "t1")).values()) == {"live"}
    # a second rebase of the same stale version is a fresh name, not a clash
    assert await s.pipeline.rebase(v2) == f"{v2}-r2"


async def test_three_concurrent_stages_and_two_tenants_all_become_retrievable(dsn: str) -> None:
    s = _stack(dsn)
    svc = make_service(s)
    versions = [
        await _upload_and_stage(s, "a.txt", "alpha"),
        await _upload_and_stage(s, "b.txt", "bravo", tenant="t2"),
        await _upload_and_stage(s, "c.txt", "charlie"),
    ]
    for v in versions:
        try:
            await svc.commit(v)
        except StaleVersion:
            await svc.commit(await s.pipeline.rebase(v))
    rows = q(dsn, LIVE_DOCS)
    assert sorted(t for t, _ in rows) == ["t1", "t1", "t2"]
    assert await _doc_statuses(dsn, "t2") and set((await _doc_statuses(dsn, "t2")).values()) == {
        "live"
    }


async def test_failed_commit_is_not_live_and_identical_reupload_recovers(dsn: str) -> None:
    s = _stack(dsn)
    svc = make_service(s)
    data = text_for("alpha")
    sub = await s.upload("a.txt", data)
    await s.run_all()
    v = index_version_for(sub.job_id)
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("DELETE FROM chunks WHERE index_version = %s", (v,))  # breaks row parity
    with pytest.raises(GateFailed):
        await svc.commit(v)
    assert set((await _doc_statuses(dsn, "t1")).values()) == {"indexing"}  # never `live`
    again = await s.upload("a.txt", data)  # identical bytes
    assert again.job_id == sub.job_id and not again.duplicate
    await s.run_all()
    await svc.commit(index_version_for(sub.job_id, 1))
    assert len(q(dsn, LIVE_DOCS)) == 1
    assert set((await _doc_statuses(dsn, "t1")).values()) == {"live"}
