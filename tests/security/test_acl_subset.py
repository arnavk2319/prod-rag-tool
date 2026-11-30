"""ACL label-subset semantics and the parent path (D-27) over real Postgres, plus RLS.

A document is readable only when the user holds EVERY label on it (and on its parent); empty
`acl_labels` is never readable. The parent path may never return a parent of another tenant, one
whose labels the user lacks, one with empty labels, or one reached through a forged `parent_id`.
"""

from collections.abc import Iterator
from datetime import date

import psycopg
import pytest
from leak_corpus import add_forged, build
from retrieval_helpers import EMB, TODAY, Doc, migrated_dsn, seed, service

from rag_platform.adapters._pg import tx
from rag_platform.adapters.sql_index_writer import vector_literal
from rag_platform.adapters.sql_retrieval import HYBRID_SQL

pytestmark = pytest.mark.integration
Q = "refund window"


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from migrated_dsn(monkeypatch)


def fs(*a: str) -> frozenset[str]:
    return frozenset(a)


async def _parents(dsn: str, labels: frozenset[str], tenant: str = "t1", as_of: date = TODAY):
    svc, _ = service(dsn, parent_top_n=10, rerank_top_n=10)
    r = await svc.retrieve(Q, tenant_id=tenant, user_labels=labels, as_of=as_of)
    return {p.parent_id for p in r.passages}, r


# ---- label subset ---------------------------------------------------------------------------
async def test_multi_label_doc_readable_only_with_all_labels(dsn: str) -> None:
    seed(dsn, [Doc("m", "refund window multi", labels=("staff", "finance"))])
    for held, ok in [
        (fs("staff"), False), (fs("finance"), False), (fs("hr"), False), (fs(), False),
        (fs("staff", "hr"), False), (fs("staff", "finance"), True),
        (fs("staff", "finance", "hr"), True),
    ]:  # fmt: skip
        got, _ = await _parents(dsn, held)
        assert (got == {"m"}) is ok, f"held={sorted(held)}"


async def test_empty_labels_unreadable_for_every_label_set(dsn: str) -> None:
    seed(dsn, [Doc("e", "refund window empty", labels=())])
    for held in (fs(), fs("staff"), fs("staff", "finance", "hr", "public", "")):
        got, r = await _parents(dsn, held)
        assert got == set() and r.weak and "c-e" not in r.candidate_ids


# ---- parent path ----------------------------------------------------------------------------
async def test_parent_never_returned_for_another_tenant(dsn: str) -> None:
    seed(dsn, [Doc("p-t1", "refund window one", tenant="t1")])
    got, r = await _parents(dsn, fs("staff"), tenant="t2")
    assert got == set() and r.sources == {} and r.weak


async def test_parent_with_label_user_lacks_is_not_returned(dsn: str) -> None:
    seed(dsn, [
        Doc("strict", "refund window strict", labels=("staff", "hr"), child_labels=("staff",)),
        Doc("open", "refund window open"),
    ])  # fmt: skip
    got, r = await _parents(dsn, fs("staff"))
    assert got == {"open"} and "c-strict" not in r.candidate_ids  # parent stricter hides the child
    got, _ = await _parents(dsn, fs("staff", "hr"))
    assert got == {"open", "strict"}


async def test_parent_with_empty_acl_labels_is_never_returned(dsn: str) -> None:
    seed(dsn, [Doc("pe", "refund window pe", labels=(), child_labels=("staff",))])
    for held in (fs("staff"), fs("staff", "finance", "hr", "public")):
        got, r = await _parents(dsn, held)
        assert got == set() and r.sources == {} and "c-pe" not in r.candidate_ids


async def test_forged_parent_id_from_another_tenant_resolves_to_nothing(dsn: str) -> None:
    docs, _ = build()
    seed(dsn, docs)
    forged = add_forged(dsn)
    allv = fs("staff", "finance", "hr", "public")
    for tenant in ("t1", "t2"):
        got, r = await _parents(dsn, allv, tenant=tenant)
        assert not set(forged) & set(r.candidate_ids)
        assert all(p.startswith(tenant) for p in got)


async def test_forged_child_alone_returns_nothing_not_even_its_target_parent(dsn: str) -> None:
    seed(dsn, [Doc("victim", "zzword unique", tenant="t2")])
    with psycopg.connect(dsn) as c:
        c.execute(
            "INSERT INTO chunks (chunk_id, index_version, tenant_id, doc_id, ordinal, text, "
            "span_start, span_end, acl_labels, effective_date, embedding_model, chunker_version, "
            "embedding, parent_id) VALUES ('forged-zz','v1','t1','dz',0,'zzword unique',0,13,"
            "'{staff}','2024-01-01',%s,'c1',%s::vector,'victim')",
            (EMB.model_id, vector_literal(EMB._one("zzword unique"))),  # noqa: SLF001
        )
        c.commit()
    svc, _ = service(dsn)
    r = await svc.retrieve("zzword unique", tenant_id="t1", user_labels=fs("staff"), as_of=TODAY)
    assert r.passages == () and r.sources == {} and "forged-zz" not in r.candidate_ids


# ---- RLS as the second layer ----------------------------------------------------------------
def _without_tenant_where(sql: str) -> str:
    out = sql.replace("c.tenant_id = %(tenant_id)s::text", "true")
    out = out.replace("p.tenant_id = %(tenant_id)s::text", "true")
    out = out.replace("AND p.tenant_id = c.tenant_id", "")
    assert "%(tenant_id)s" not in out, "the stripped statement must carry no tenant predicate"
    return out


async def _raw(dsn: str, role: str | None, guc: str | None) -> tuple[set[str], set[str]]:
    params = {
        "tenant_id": "ignored", "labels": ["staff"], "as_of": TODAY,
        "qvec": vector_literal(EMB._one(Q)), "q": Q,  # noqa: SLF001
        "n_vec": 50, "n_txt": 50, "k": 60, "keep": 50,
    }  # fmt: skip
    async with tx(dsn, role=role, tenant_id=guc) as c:
        cur = await c.execute(_without_tenant_where(HYBRID_SQL), params)
        row = await cur.fetchone()
    assert row is not None
    return (
        {x["tenant_id"] for x in row["children"]},
        {x["tenant_id"] for x in row["parents"]},
    )


async def test_rls_second_layer_with_explicit_tenant_where_removed(dsn: str) -> None:
    docs, _ = build()
    seed(dsn, docs)
    # control: the stripped statement WITHOUT rag_app/RLS (superuser) does see both tenants,
    # so the zero below is RLS doing the work, not an empty corpus.
    kids, pars = await _raw(dsn, None, None)
    assert kids == {"t1", "t2"} and pars == {"t1", "t2"}
    for tenant in ("t1", "t2"):
        kids, pars = await _raw(dsn, "rag_app", tenant)
        assert kids == {tenant} and pars == {tenant}
    kids, pars = await _raw(dsn, "rag_app", None)  # no tenant GUC: fail closed
    assert kids == set() and pars == set()
    kids, pars = await _raw(dsn, "rag_app", "t3")  # unknown tenant sees nothing
    assert kids == set() and pars == set()


# ---- stale ----------------------------------------------------------------------------------
async def test_superseded_chunk_never_returned_after_supersession(dsn: str) -> None:
    switch = date(2025, 6, 1)
    seed(dsn, [
        Doc("old", "refund window economy", effective=date(2024, 1, 1), expires=switch),
        Doc("new", "refund window business", effective=switch),
    ])  # fmt: skip
    before = [date(2024, 1, 1), date(2025, 1, 1), date(2025, 5, 31)]
    after = [switch, date(2025, 6, 2), date(2026, 6, 1), date(2030, 1, 1)]
    for d in before:
        got, r = await _parents(dsn, fs("staff"), as_of=d)
        assert got == {"old"} and "c-new" not in r.candidate_ids, d
    for d in after:
        got, r = await _parents(dsn, fs("staff"), as_of=d)
        assert got == {"new"} and "c-old" not in r.candidate_ids, d
    got, r = await _parents(dsn, fs("staff"), as_of=date(2023, 1, 1))  # before both
    assert got == set() and r.weak
