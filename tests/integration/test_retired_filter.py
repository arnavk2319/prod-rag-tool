"""Retrieval hides retired documents inside the SQL (vector arm, text arm, parent fetch).

Real Postgres (TEST_DATABASE_URL). The filter is by document status, not by index version.
"""

from collections.abc import Iterator

import psycopg
import pytest
from retrieval_helpers import TODAY, Doc, migrated_dsn, seed, service, set_live

pytestmark = pytest.mark.integration
STAFF = frozenset({"staff"})
Q = "refund window thirty days"
A_TEXT = "The refund window is thirty days after purchase."
B_TEXT = "Shipping refund window rules are thirty days for parcels."


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from migrated_dsn(monkeypatch)


def _docrow(dsn: str, tenant: str, doc_id: str, status: str = "active") -> None:
    with psycopg.connect(dsn) as c:
        c.execute(
            "INSERT INTO documents (doc_id, tenant_id, title, doc_hash, acl_labels, status) "
            "VALUES (%s,%s,'t',%s,'{staff}',%s)",
            (doc_id, tenant, f"h-{tenant}-{doc_id}", status),
        )


def retire(dsn: str, tenant: str, doc_id: str) -> None:
    with psycopg.connect(dsn) as c:
        c.execute(
            "UPDATE documents SET status='retired' WHERE tenant_id=%s AND doc_id=%s",
            (tenant, doc_id),
        )


async def _seen(dsn: str, tenant: str = "t1", **cfg: object) -> tuple[set[str], set[str]]:
    svc, _ = service(dsn, **cfg)
    r = await svc.retrieve(Q, tenant_id=tenant, user_labels=STAFF, as_of=TODAY)
    parents = {p.parent_id for p in r.passages}
    children = {c.chunk_id for p in r.passages for c in p.children}
    return parents, children


def _corpus(dsn: str) -> None:
    seed(dsn, [
        Doc("pa", A_TEXT, doc_id="doc-a"),
        Doc("pb", B_TEXT, doc_id="doc-b"),
        Doc("pc", A_TEXT, tenant="t2", doc_id="doc-a"),  # same doc id, other tenant
    ])  # fmt: skip
    for tenant, doc in (("t1", "doc-a"), ("t1", "doc-b"), ("t2", "doc-a")):
        _docrow(dsn, tenant, doc)


@pytest.mark.parametrize("cfg", [{}, {"vector_top_k": 0}, {"text_top_k": 0}])
async def test_retired_document_disappears_on_every_path(dsn: str, cfg: dict[str, int]) -> None:
    _corpus(dsn)
    parents, _ = await _seen(dsn, **cfg)
    assert {"pa", "pb"} <= parents
    retire(dsn, "t1", "doc-a")
    parents, children = await _seen(dsn, **cfg)
    assert "pa" not in parents and "c-pa" not in children
    assert "pb" in parents  # same tenant, other document: unaffected
    other, _ = await _seen(dsn, "t2", **cfg)
    assert other == {"pc"}  # same doc id in another tenant: unaffected


async def test_retired_parent_cannot_surface_through_a_forged_child_link(dsn: str) -> None:
    _corpus(dsn)
    with psycopg.connect(dsn) as c:  # an active doc's child points at the retired doc's parent
        c.execute("UPDATE chunks SET parent_id='pa' WHERE chunk_id='c-pb' AND tenant_id='t1'")
    retire(dsn, "t1", "doc-a")
    parents, children = await _seen(dsn)
    assert "pa" not in parents and "c-pa" not in children
    assert "pb" not in parents  # its parent is gone, so the child is unreachable (existing EXISTS)


async def test_rollback_to_an_older_version_still_hides_the_retired_document(dsn: str) -> None:
    seed(dsn, [
        Doc("pa", A_TEXT, doc_id="doc-a", version="v1"),
        Doc("pb", B_TEXT, doc_id="doc-b", version="v1"),
        Doc("pa", A_TEXT, doc_id="doc-a", version="v2"),
        Doc("pb", B_TEXT, doc_id="doc-b", version="v2"),
    ], live="v2")  # fmt: skip
    for doc in ("doc-a", "doc-b"):
        _docrow(dsn, "t1", doc)
    retire(dsn, "t1", "doc-a")
    for version in ("v2", "v1"):  # live, then rolled back to the older version
        with psycopg.connect(dsn) as c:
            set_live(c, version)
        parents, _ = await _seen(dsn)
        assert "pa" not in parents and "pb" in parents, version
    with psycopg.connect(dsn) as c:  # the old version still physically holds the chunk text
        n = c.execute("SELECT count(*) FROM chunks WHERE index_version='v1' AND doc_id='doc-a'")
        row = n.fetchone()
    assert row is not None and row[0] == 1


async def test_missing_document_row_does_not_fail_or_hide_the_chunk(dsn: str) -> None:
    seed(dsn, [Doc("pa", A_TEXT, doc_id="doc-a")])  # no documents row at all
    parents, _ = await _seen(dsn)
    assert parents == {"pa"}


async def test_other_tenants_retired_flag_neither_hides_nor_reveals(dsn: str) -> None:
    _corpus(dsn)
    retire(dsn, "t2", "doc-a")  # t2 retires ITS doc-a; t1's doc-a keeps serving
    parents, _ = await _seen(dsn, "t1")
    assert {"pa", "pb"} <= parents
    assert await _seen(dsn, "t2") == (set(), set())
