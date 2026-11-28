"""T-012 edge probes over real Postgres (ACL, dates, tenancy, versions, RRF, budget, GUC, logs).

Skipped unless TEST_DATABASE_URL points at a throwaway Postgres with pgvector >= 0.8.
"""

import asyncio
import math
import random
from collections.abc import Iterator
from datetime import date

import psycopg
import pytest
from retrieval_helpers import EMB, TODAY, Doc, make_version, migrated_dsn, seed, service, set_live
from structlog.testing import capture_logs

from rag_platform.adapters._pg import tx
from rag_platform.adapters.sql_retrieval import SqlHybridSearch
from rag_platform.domain.errors import ValidationFailed
from rag_platform.services.retrieval.service import RetrievalConfig

pytestmark = pytest.mark.integration
STAFF = frozenset({"staff"})
Q = "refund window"


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from migrated_dsn(monkeypatch)


async def _ids(
    dsn: str, q: str = Q, labels: frozenset[str] = STAFF, tenant: str = "t1",
    as_of: date = TODAY, **cfg: object,
) -> list[str]:  # fmt: skip
    svc, _ = service(dsn, **cfg)
    r = await svc.retrieve(q, tenant_id=tenant, user_labels=labels, as_of=as_of)
    return [p.parent_id for p in r.passages]


# ---- ACL ------------------------------------------------------------------------------------
async def test_empty_labels_never_returned_at_child_or_parent_for_any_user(dsn: str) -> None:
    seed(dsn, [
        Doc("e_both", "refund window a", labels=()),
        Doc("e_par", "refund window b", labels=(), child_labels=("staff",)),
        Doc("e_kid", "refund window c", labels=("staff",), child_labels=()),
        Doc("ok", "refund window d"),
    ])  # fmt: skip
    for user in (frozenset(), STAFF, frozenset({"staff", "public", "manager", ""})):
        assert set(await _ids(dsn, labels=user)) <= {"ok"}


async def test_user_labels_superset_subset_and_none(dsn: str) -> None:
    seed(dsn, [
        Doc("ab", "refund window ab", labels=("a", "b")),
        Doc("a", "refund window a", labels=("a",)),
    ])  # fmt: skip
    assert set(await _ids(dsn, labels=frozenset({"a", "b", "c"}))) == {"ab", "a"}  # superset
    assert await _ids(dsn, labels=frozenset({"a"})) == ["a"]  # subset of doc labels: ab hidden
    assert await _ids(dsn, labels=frozenset({"zzz"})) == []  # disjoint
    assert await _ids(dsn, labels=frozenset()) == []  # none


async def test_parent_stricter_than_child_is_hidden_even_for_a_user_holding_both(dsn: str) -> None:
    seed(dsn, [Doc("p", "refund window x", labels=("manager",), child_labels=("staff",))])
    assert await _ids(dsn, labels=frozenset({"staff"})) == []
    assert await _ids(dsn, labels=frozenset({"manager"})) == []  # child needs staff


async def test_child_and_parent_with_different_but_both_permitted_labels(dsn: str) -> None:
    """Both rows are within the user's labels, so a user holding both is entitled to the parent."""
    seed(dsn, [Doc("p", "refund window x", labels=("staff", "public"), child_labels=("staff",))])
    assert await _ids(dsn, labels=frozenset({"staff", "public"})) == ["p"]


# ---- dates ----------------------------------------------------------------------------------
async def test_as_of_boundaries_child_and_parent(dsn: str) -> None:
    d = date(2026, 3, 10)
    seed(dsn, [
        Doc("eff_eq", "refund window one", effective=d),
        Doc("exp_eq", "refund window two", expires=d),
        Doc("exp_next", "refund window three", expires=date(2026, 3, 11)),
        Doc("eff_next", "refund window four", effective=date(2026, 3, 11)),
        # parent in range, child expires exactly at as_of
        Doc("kid_exp", "refund window five", child_effective=date(2024, 1, 1), child_expires=d),
        # child in range, parent expires exactly at as_of
        Doc("par_exp", "refund window six", expires=d,
            child_effective=date(2024, 1, 1), child_expires=date(2030, 1, 1)),
    ])  # fmt: skip
    assert set(await _ids(dsn, as_of=d, parent_top_n=10)) == {"eff_eq", "exp_next"}
    assert set(await _ids(dsn, as_of=date(2026, 3, 9), parent_top_n=10)) == {
        "exp_eq", "exp_next", "kid_exp", "par_exp",
    }  # fmt: skip


# ---- tenancy --------------------------------------------------------------------------------
async def test_hostile_tenant_ids_return_nothing(dsn: str) -> None:
    seed(dsn, [Doc("p1", "refund window a"), Doc("p2", "refund window b", tenant="t2")])
    for t in ("t1' OR '1'='1", "t1 ", "T1", "%", "t1;--", "t_", "t%"):
        assert await _ids(dsn, tenant=t) == [], t
    for blank in ("", "  "):  # T-013: an empty tenant id is rejected, not just empty-handed
        with pytest.raises(ValidationFailed):
            await _ids(dsn, tenant=blank)


async def test_same_parent_and_chunk_ids_in_two_tenants_do_not_mix(dsn: str) -> None:
    kids = [("same-chunk", "refund window shared text")]
    seed(dsn, [
        Doc("same-parent", "refund window TENANT ONE secret", tenant="t1", children=kids),
        Doc("same-parent", "refund window TENANT TWO secret", tenant="t2", children=kids),
    ])  # fmt: skip
    for t, word in (("t1", "ONE"), ("t2", "TWO")):
        svc, _ = service(dsn)
        r = await svc.retrieve(Q, tenant_id=t, user_labels=STAFF, as_of=TODAY)
        assert [p.parent_id for p in r.passages] == ["same-parent"]
        assert word in r.passages[0].text and r.passages[0].children[0].chunk_id == "same-chunk"


async def test_child_of_other_tenant_pointing_at_this_tenants_parent_is_not_served(
    dsn: str,
) -> None:
    seed(dsn, [Doc("p1", "refund window mine", tenant="t1")])
    # a t2 chunk (best match) forged to reference t1's parent id
    with psycopg.connect(dsn) as c:
        v = EMB._one("refund window")  # noqa: SLF001
        from rag_platform.adapters.sql_index_writer import vector_literal

        c.execute(
            "INSERT INTO chunks (chunk_id, index_version, tenant_id, doc_id, ordinal, text, "
            "span_start, span_end, acl_labels, effective_date, embedding_model, chunker_version, "
            "embedding, parent_id) VALUES ('forged','v1','t2','dx',0,'refund window',0,13,"
            "'{staff}','2024-01-01',%s,'c1',%s::vector,'p1')",
            (EMB.model_id, vector_literal(v)),
        )
        c.commit()
    assert await _ids(dsn, tenant="t2") == []
    r = await service(dsn)[0].retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert "forged" not in r.candidate_ids and [p.parent_id for p in r.passages] == ["p1"]


async def test_rls_without_tenant_filter_still_isolates(dsn: str) -> None:
    """The adapter's own predicates are not the only guard: RLS as rag_app hides other tenants."""
    seed(dsn, [Doc("p1", "refund window a"), Doc("p2", "refund window b", tenant="t2")])
    async with tx(dsn, role="rag_app", tenant_id="t1") as c:
        rows = await (await c.execute("SELECT tenant_id FROM chunks")).fetchall()
        prows = await (await c.execute("SELECT tenant_id FROM parent_chunks")).fetchall()
    assert {r["tenant_id"] for r in rows + prows} == {"t1"}


# ---- versions -------------------------------------------------------------------------------
async def test_staged_and_old_versions_never_served_and_swap_takes_effect(dsn: str) -> None:
    seed(dsn, [
        Doc("v1doc", "refund window one", version="v1"),
        Doc("v2doc", "refund window two", version="v2"),
        Doc("v3doc", "refund window three refund window", version="v3"),  # staged, best match
    ], live="v1")  # fmt: skip
    assert await _ids(dsn) == ["v1doc"]
    with psycopg.connect(dsn) as c:
        set_live(c, "v2")
    r = await service(dsn)[0].retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert [p.parent_id for p in r.passages] == ["v2doc"] and r.index_version == "v2"
    with psycopg.connect(dsn) as c:
        set_live(c, "v1")  # rollback
    assert await _ids(dsn) == ["v1doc"]


async def test_concurrent_alias_swap_returns_one_consistent_version(dsn: str) -> None:
    seed(dsn, [
        Doc("a1", "refund window alpha", version="v1"),
        Doc("b1", "refund window beta", version="v2"),
    ], live="v1")  # fmt: skip
    svc, _ = service(dsn)

    async def swapper() -> None:
        for i in range(10):
            with psycopg.connect(dsn) as c:
                set_live(c, "v2" if i % 2 == 0 else "v1")
            await asyncio.sleep(0)

    async def search() -> tuple[str | None, list[str]]:
        r = await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
        return r.index_version, [p.parent_id for p in r.passages]

    res = await asyncio.gather(swapper(), *[search() for _ in range(20)])
    for ver, ids in res[1:]:
        assert (ver, tuple(ids)) in {("v1", ("a1",)), ("v2", ("b1",))}


async def test_empty_corpus_and_empty_live_version(dsn: str) -> None:
    with psycopg.connect(dsn) as c:
        make_version(c, "v1")
        set_live(c, "v1")
    svc, rr = service(dsn)
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert r.weak and r.passages == () and r.index_version == "v1" and rr.calls == 0


# ---- query inputs ---------------------------------------------------------------------------
async def test_odd_queries_are_safe_and_stopword_only_matches_nothing_by_text(dsn: str) -> None:
    seed(dsn, [Doc("p1", "refund window thirty days"), Doc("p2", "the and of to")])
    svc, _ = service(dsn)
    qs = [
        '"', "''", '""""', "-", "OR", "or or or", "-refund", '"refund window" -days',
        "a\\b", "\\", "'; DROP TABLE chunks; --", "refund' OR '1'='1", "(((", ")))", "{}[]",
        "the", "the and of to", "退款 政策", "ｒｅｆｕｎｄ", "‮​", "é" * 1500,
        "refund " * 280, "\t\n refund \n", "%(q)s %s", ":qvec", "$1", "💥",
    ]  # fmt: skip
    for q in qs:
        r = await svc.retrieve(q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
        assert r.status in ("ok", "weak")
    with psycopg.connect(dsn) as c:  # nothing was dropped
        assert c.execute("SELECT count(*) FROM chunks").fetchone() == (2,)


async def test_nul_in_query_is_rejected_cleanly(dsn: str) -> None:
    from rag_platform.domain.errors import ValidationFailed

    seed(dsn, [Doc("p1", "refund window")])
    svc, _ = service(dsn)
    with pytest.raises(ValidationFailed):
        await svc.retrieve("refund\x00window", tenant_id="t1", user_labels=STAFF, as_of=TODAY)


async def test_query_length_cap_is_inclusive(dsn: str) -> None:
    seed(dsn, [Doc("p1", "refund window")])
    svc, _ = service(dsn, max_query_chars=50)
    q50 = "r" * 50
    await svc.retrieve(q50, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    from rag_platform.domain.errors import ValidationFailed

    with pytest.raises(ValidationFailed):
        await svc.retrieve("r" * 51, tenant_id="t1", user_labels=STAFF, as_of=TODAY)


# ---- RRF vs a pure-python reference ---------------------------------------------------------
async def test_rrf_matches_python_reference_on_random_data(dsn: str) -> None:
    rng = random.Random(5)  # noqa: S311
    vocab = [f"w{i}" for i in range(12)]
    docs = [Doc(f"p{i}", " ".join(rng.choices(vocab, k=rng.randint(2, 8)))) for i in range(60)]
    seed(dsn, docs)
    cfg = RetrievalConfig(vector_top_k=15, text_top_k=10, rrf_k=60, rrf_keep=12)
    query = "w1 w2 w3"
    qvec = await EMB.embed_query(query)

    def cos(a: tuple[float, ...], b: tuple[float, ...]) -> float:
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(x * x for x in b))
        return 1 - sum(x * y for x, y in zip(a, b, strict=True)) / (na * nb)

    dist = {f"c-{d.parent_id}": cos(qvec, EMB._one(d.text)) for d in docs}  # noqa: SLF001
    vec_rank = {
        cid: i + 1
        for i, (cid, _) in enumerate(sorted(dist.items(), key=lambda kv: (kv[1], kv[0]))[:15])
    }
    with psycopg.connect(dsn) as c:
        rows = c.execute(
            "SELECT chunk_id FROM chunks, websearch_to_tsquery('english', %s) q "
            "WHERE tsv @@ q ORDER BY ts_rank_cd(tsv, q) DESC, chunk_id LIMIT 10",
            (query,),
        ).fetchall()
    txt_rank = {r[0]: i + 1 for i, r in enumerate(rows)}
    ref: dict[str, float] = {}
    for rank in (vec_rank, txt_rank):
        for cid, rk in rank.items():
            ref[cid] = ref.get(cid, 0.0) + 1.0 / (60 + rk)
    want = sorted(ref.items(), key=lambda kv: (-kv[1], kv[0]))[:12]

    cand = await SqlHybridSearch(dsn, cfg).fetch(
        query, qvec, tenant_id="t1", user_labels=STAFF, as_of=TODAY
    )
    got = [(c.chunk.chunk_id, c.score) for c in cand.children]
    assert [g[0] for g in got] == [w[0] for w in want]
    for (_, gs), (_, ws) in zip(got, want, strict=True):
        assert gs == pytest.approx(ws, abs=1e-12)


async def test_top_k_limits_respected(dsn: str) -> None:
    seed(dsn, [Doc(f"p{i}", f"refund window item{i}") for i in range(30)])
    cfg = RetrievalConfig(vector_top_k=3, text_top_k=2, rrf_keep=4)
    cand = await SqlHybridSearch(dsn, cfg).fetch(
        Q, await EMB.embed_query(Q), tenant_id="t1", user_labels=STAFF, as_of=TODAY
    )
    assert len(cand.children) <= 4
    cfg = RetrievalConfig(vector_top_k=3, text_top_k=2, rrf_keep=50)
    cand = await SqlHybridSearch(dsn, cfg).fetch(
        Q, await EMB.embed_query(Q), tenant_id="t1", user_labels=STAFF, as_of=TODAY
    )
    assert len(cand.children) <= 5  # union of the two legs
    assert set(cand.parents) == {c.chunk.parent_id for c in cand.children}


async def test_rerank_to_five_and_parents_capped_and_distinct(dsn: str) -> None:
    docs = [
        Doc(
            f"p{i}",
            f"refund window unique{i}",
            children=[(f"k{i}a", f"refund window u{i}a"), (f"k{i}b", f"refund window u{i}b")],
        )
        for i in range(10)
    ]
    seed(dsn, docs)
    svc, _ = service(dsn)
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    ids = [p.parent_id for p in r.passages]
    assert len(ids) == len(set(ids)) <= 3
    assert sum(len(p.children) for p in r.passages) <= 5


# ---- token budget ---------------------------------------------------------------------------
async def test_budget_exact_boundary_and_single_oversized_parent(dsn: str) -> None:
    text = "refund window " + " ".join(f"w{i}" for i in range(18))  # 20 whitespace tokens
    seed(dsn, [Doc("p1", text)])
    for budget, truncated in ((20, False), (21, False), (19, True), (5, True)):
        svc, _ = service(dsn, token_budget=budget)
        r = await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
        assert [p.truncated for p in r.passages] == [truncated], budget
        assert r.passages[0].token_count <= budget
    svc, _ = service(dsn, token_budget=0)
    assert (await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)).weak


# ---- GUC scoping, statement shape, logs, concurrency ----------------------------------------
async def test_iterative_scan_guc_is_transaction_local_and_not_leaked(dsn: str) -> None:
    seed(dsn, [Doc("p1", "refund window")])
    seen: dict[str, str] = {}
    import rag_platform.adapters.sql_retrieval as sr

    real = sr.tx
    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def probe(*a, **k):  # type: ignore[no-untyped-def]
        async with real(*a, **k) as c:
            yield c
            row = await (
                await c.execute("SELECT current_setting('hnsw.iterative_scan')")
            ).fetchone()
            seen["in_tx"] = row["current_setting"]

    sr.tx = probe  # type: ignore[assignment]
    try:
        await _ids(dsn)
    finally:
        sr.tx = real  # type: ignore[assignment]
    assert seen["in_tx"] == "relaxed_order"
    for _ in range(3):  # fresh sessions, same role: setting is back to the default
        async with tx(dsn, role="rag_app", tenant_id="t1") as c:
            row = await (
                await c.execute("SELECT current_setting('hnsw.iterative_scan', true)")
            ).fetchone()
            assert row["current_setting"] in (None, "off")
            row = await (
                await c.execute("SELECT current_setting('hnsw.ef_search', true)")
            ).fetchone()
            assert row["current_setting"] in (None, "40")


async def test_one_round_trip_three_statements_only(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import asynccontextmanager

    import rag_platform.adapters.sql_retrieval as sr

    seed(dsn, [Doc("p1", "refund window")])
    seen: list[str] = []
    real = sr.tx

    class Spy:
        def __init__(self, c):  # type: ignore[no-untyped-def]
            self._c = c

        def pipeline(self):  # type: ignore[no-untyped-def]
            return self._c.pipeline()

        async def execute(self, query, params=None):  # type: ignore[no-untyped-def]
            seen.append(str(query))
            return await self._c.execute(query, params)

    @asynccontextmanager
    async def spy(*a, **k):  # type: ignore[no-untyped-def]
        async with real(*a, **k) as c:
            yield Spy(c)

    monkeypatch.setattr(sr, "tx", spy)
    await _ids(dsn)
    assert len(seen) == 3 and sum("FROM chunks" in s for s in seen) == 1


async def test_logs_carry_ids_and_scores_not_query_or_text(dsn: str) -> None:
    seed(dsn, [Doc("p1", "confidential salary figure 123-45-6789 refund")])
    pii_query = "jane.doe@example.com salary refund"
    svc, _ = service(dsn)
    with capture_logs() as logs:
        await svc.retrieve(pii_query, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
        await svc.retrieve("zzzz nomatchword", tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    blob = repr(logs)
    assert logs and "jane.doe" not in blob and "123-45-6789" not in blob
    assert "salary" not in blob and "nomatchword" not in blob


async def test_parallel_searches_across_tenants_stay_isolated(dsn: str) -> None:
    seed(dsn, [Doc(f"p{t}", f"refund window of {t}", tenant=t) for t in ("t1", "t2", "t3", "t4")])
    svc, _ = service(dsn)

    async def one(t: str) -> tuple[str, list[str]]:
        r = await svc.retrieve(Q, tenant_id=t, user_labels=STAFF, as_of=TODAY)
        return t, [p.parent_id for p in r.passages]

    res = await asyncio.gather(*[one(f"t{1 + i % 4}") for i in range(40)])
    assert all(ids == [f"p{t}"] for t, ids in res)
