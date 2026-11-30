"""Adversarial probes: SQL mutation (the oracle can fail), SQL vs in-memory parity, hostile input.

Needs TEST_DATABASE_URL. The mutated statements run as the superuser so RLS cannot mask them;
the real statement is also run that way to prove its own predicates (not only RLS) isolate.
"""

import random
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import date, timedelta

import psycopg
import pytest
from evals.metrics_leak import InMemorySource, Rec
from leak_corpus import D0, SWITCH, build
from psycopg.rows import dict_row
from retrieval_helpers import EMB, TODAY, Doc, migrated_dsn, seed, service

from rag_platform.adapters._pg import tx
from rag_platform.adapters.sql_index_writer import vector_literal
from rag_platform.adapters.sql_retrieval import HYBRID_SQL

pytestmark = pytest.mark.integration
Q = "refund window policy"
ALL = ["staff", "finance", "hr", "public"]
STAFF = frozenset({"staff"})


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from migrated_dsn(monkeypatch)


def _params(tenant: str, labels: list[str], as_of: date, q: str = Q) -> dict[str, object]:
    return {
        "tenant_id": tenant, "labels": labels, "as_of": as_of,
        "qvec": vector_literal(EMB._one(q)), "q": q,  # noqa: SLF001
        "n_vec": 500, "n_txt": 500, "k": 60, "keep": 500,
    }  # fmt: skip


def _run(dsn: str, sql: str, params: dict[str, object]) -> tuple[set[str], set[str]]:
    """Superuser, no GUC: only the statement's own predicates apply. (parent ids, child ids)."""
    with psycopg.connect(dsn, row_factory=dict_row) as c:
        row = c.execute(sql, params).fetchone()  # type: ignore[arg-type]
    assert row is not None
    return {p["parent_id"] for p in row["parents"]}, {k["chunk_id"] for k in row["children"]}


def _bad(truth: dict, tenant: str, user: frozenset[str], as_of: date, pids: set[str]) -> set[str]:  # type: ignore[type-arg]
    return {p for p in pids if p not in truth or not truth[p].visible(tenant, user, as_of)}


CASES = [
    (t, lab, d)
    for t in ("t1", "t2")
    for lab in (ALL, ["staff"], ["staff", "finance"], ["staff", "hr"], [])
    for d in (D0, date(2025, 5, 31), SWITCH, TODAY)
]


def test_real_statement_isolates_without_rls(dsn: str) -> None:
    docs, truth = build()
    seed(dsn, docs)
    for tenant, lab, d in CASES:
        pids, _ = _run(dsn, HYBRID_SQL, _params(tenant, lab, d))
        assert not _bad(truth, tenant, frozenset(lab), d, pids), (tenant, lab, d)


_EXISTS = "AND EXISTS (SELECT 1 FROM parent_chunks p WHERE"
MUTATIONS = {
    "tenant": [
        ("c.tenant_id = %(tenant_id)s::text", "true"),
        ("p.tenant_id = %(tenant_id)s::text", "true"),
        ("AND p.tenant_id = c.tenant_id", ""),
    ],
    "child_acl": [("AND c.acl_labels <@ %(labels)s::text[]", "")],
    "parent_acl": [("AND p.acl_labels <@ %(labels)s::text[]", "")],
    "child_card": [("AND cardinality(c.acl_labels) > 0", "")],
    "parent_card": [("AND cardinality(p.acl_labels) > 0", "")],
    "child_eff": [("AND c.effective_date <= %(as_of)s::date", "")],
    "parent_eff": [("AND p.effective_date <= %(as_of)s::date", "")],
    "child_exp": [("AND (c.expires_date IS NULL OR c.expires_date > %(as_of)s::date)", "")],
    "parent_exp": [("AND (p.expires_date IS NULL OR p.expires_date > %(as_of)s::date)", "")],
    "parent_exists": [(_EXISTS, "AND true OR EXISTS (SELECT 1 FROM parent_chunks p WHERE")],
}


@pytest.mark.parametrize("name", sorted(MUTATIONS))
def test_oracle_detects_each_sql_mutation(dsn: str, name: str) -> None:
    """If a mutated statement cannot be caught by the oracle, the leak tests are vacuous."""
    docs, truth = build()
    seed(dsn, docs)
    sql = HYBRID_SQL
    for old, new in MUTATIONS[name]:
        assert old in sql, f"mutation target vanished: {old}"
        sql = sql.replace(old, new)
    caught = False
    for tenant, lab, d in CASES:
        pids, _ = _run(dsn, sql, _params(tenant, lab, d))
        caught |= bool(_bad(truth, tenant, frozenset(lab), d, pids))
    assert caught, f"mutation {name} is invisible to the oracle"


def test_forged_child_alone_detects_missing_tenant_on_parent_join(dsn: str) -> None:
    seed(dsn, [Doc("victim", "zzword unique", tenant="t2")])
    with psycopg.connect(dsn) as c:
        c.execute(
            "INSERT INTO chunks (chunk_id, index_version, tenant_id, doc_id, ordinal, text, "
            "span_start, span_end, acl_labels, effective_date, embedding_model, chunker_version, "
            "embedding, parent_id) VALUES ('f','v1','t1','dz',0,'zzword unique',0,13,'{staff}',"
            "'2024-01-01',%s,'c1',%s::vector,'victim')",
            (EMB.model_id, vector_literal(EMB._one("zzword unique"))),  # noqa: SLF001
        )
        c.commit()
    p = _params("t1", ["staff"], TODAY, "zzword unique")
    assert _run(dsn, HYBRID_SQL, p) == (set(), set())
    mutated = HYBRID_SQL.replace("AND p.tenant_id = c.tenant_id", "")
    mutated = mutated.replace("p.tenant_id = %(tenant_id)s::text", "true")
    pids, kids = _run(dsn, mutated, p)
    assert "victim" in pids or "f" in kids, "forged-parent mutation not observable"


# ---- SQL vs in-memory parity on random data --------------------------------------------------
def _rand_recs(rng: random.Random, n: int) -> list[Rec]:
    days = [D0 + timedelta(days=x) for x in (-1, 0, 1, 30)]
    out = []
    for i in range(n):
        labels = frozenset(rng.sample(ALL, rng.randint(0, 3)))
        eff = rng.choice(days)
        exp = rng.choice([None, *days])
        out.append(Rec(f"p{i}", f"c-p{i}", rng.choice(("t1", "t2")), labels, f"{Q} w{i}", eff, exp))
    return out


async def test_sql_and_in_memory_source_agree_on_random_data(dsn: str) -> None:
    rng = random.Random(7)  # noqa: S311
    recs = _rand_recs(rng, 80)
    seed(
        dsn,
        [
            Doc(r.parent_id, r.text, tenant=r.tenant, labels=tuple(sorted(r.labels)),
                effective=r.effective, expires=r.expires)
            for r in recs
        ],
    )  # fmt: skip
    mem = InMemorySource(recs)
    for _ in range(120):
        tenant = rng.choice(("t1", "t2"))
        user = frozenset(rng.sample(ALL, rng.randint(0, 4)))
        as_of = D0 + timedelta(days=rng.randint(-2, 32))
        cs = await mem.fetch(Q, (0.0,), tenant_id=tenant, user_labels=user, as_of=as_of)
        pids, _ = _run(dsn, HYBRID_SQL, _params(tenant, sorted(user), as_of))
        assert pids == set(cs.parents), (tenant, sorted(user), as_of)


# ---- hostile strings ----------------------------------------------------------------------
HOSTILE = [
    "t1' OR '1'='1", 't1"; --', "{t1}", "t1,t2", "t1 ", "T1", "tı", "‮t1",
    "t1" * 5000, "%", "t_", "*",
]  # fmt: skip
HOSTILE_LABELS = [
    "staff'", "{staff}", "staff,finance", '"staff"', "staff\\", "STAFF", "stäff",
    "s" * 10000, "", "*", "{}", "NULL", "ARRAY['staff']",
]  # fmt: skip


async def test_hostile_tenant_ids_return_nothing(dsn: str) -> None:
    docs, _ = build()
    seed(dsn, docs)
    svc, _ = service(dsn)
    for t in HOSTILE:
        r = await svc.retrieve(Q, tenant_id=t, user_labels=frozenset(ALL), as_of=TODAY)
        assert r.passages == () and r.candidate_ids == (), repr(t[:20])


async def test_hostile_labels_never_grant_access(dsn: str) -> None:
    docs, truth = build()
    seed(dsn, docs)
    svc, _ = service(dsn, parent_top_n=10, rerank_top_n=10)
    for lab in HOSTILE_LABELS:
        r = await svc.retrieve(Q, tenant_id="t1", user_labels=frozenset({lab}), as_of=TODAY)
        assert r.passages == (), repr(lab[:20])
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=frozenset({"{staff,hr}"}), as_of=TODAY)
    assert r.passages == ()  # an array-literal label is one label, not two
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=frozenset({"staff", "*"}), as_of=TODAY)
    assert all(truth[p.parent_id].parent_labels <= {"staff", "*"} for p in r.passages)


async def test_hostile_labels_stored_in_the_corpus_stay_literal(dsn: str) -> None:
    seed(
        dsn,
        [
            Doc("odd", "refund window odd", labels=("{a,b}",)),
            Doc("ok", "refund window ok", labels=("a", "b")),
        ],
    )
    svc, _ = service(dsn, parent_top_n=10, rerank_top_n=10)
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=frozenset({"a", "b"}), as_of=TODAY)
    assert {p.parent_id for p in r.passages} == {"ok"}


@pytest.mark.parametrize(
    "q",
    [
        "refund | !window", "refund & (", "x'; --", "-alphatwo", "alphatwo OR alphaone",
        '"alphatwo"', "alphatwo:*", "\x01\x02",
    ],
)  # fmt: skip
async def test_query_text_naming_other_tenant_or_tsquery_syntax_never_leaks(
    dsn: str, q: str
) -> None:
    docs, truth = build()
    seed(dsn, docs)
    svc, _ = service(dsn, parent_top_n=10, rerank_top_n=10)
    r = await svc.retrieve(q, tenant_id="t1", user_labels=frozenset(ALL), as_of=TODAY)
    assert all(truth[p.parent_id].tenant == "t1" and "alphatwo" not in p.text for p in r.passages)


# ---- lifecycle: delete, alias swap/rollback ------------------------------------------------
async def test_deleted_chunks_and_orphaned_children_are_not_retrievable(dsn: str) -> None:
    seed(dsn, [Doc("gone", "refund window gone"), Doc("kept", "refund window kept")])
    with psycopg.connect(dsn) as c:
        c.execute("DELETE FROM chunks WHERE parent_id = 'gone'")
        c.commit()
    svc, _ = service(dsn, parent_top_n=10, rerank_top_n=10)
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert {p.parent_id for p in r.passages} == {"kept"}
    with psycopg.connect(dsn) as c:  # parent deleted, child left behind
        c.execute("DELETE FROM parent_chunks WHERE parent_id = 'kept'")
        c.commit()
    r = await svc.retrieve(Q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert r.passages == () and r.candidate_ids == ()


async def test_alias_swap_and_rollback_only_expose_the_callers_tenant(dsn: str) -> None:
    seed(dsn, [Doc("a1", "refund window v1 one"), Doc("b1", "refund window v1 two", tenant="t2")])
    seed(
        dsn,
        [
            Doc("a2", "refund window v2 one", version="v2"),
            Doc("b2", "refund window v2 two", tenant="t2", version="v2"),
        ],
        live="v1",
    )
    svc, _ = service(dsn, parent_top_n=10, rerank_top_n=10)
    for live in ("v2", "v1", "v2"):
        with psycopg.connect(dsn) as c:
            c.execute("UPDATE index_alias SET index_version = %s WHERE alias = 'live'", (live,))
            c.commit()
        for t, pre in (("t1", "a"), ("t2", "b")):
            r = await svc.retrieve(Q, tenant_id=t, user_labels=STAFF, as_of=TODAY)
            assert {p.parent_id for p in r.passages} == {f"{pre}{live[1]}"}, (live, t)


async def test_same_parent_and_doc_ids_in_two_tenants_do_not_cross(dsn: str) -> None:
    seed(dsn, [Doc("same", "refund window mine", doc_id="d")])
    seed(
        dsn,
        [Doc("same", "refund window theirs", tenant="t2", doc_id="d", children=[("c-t2", "x")])],
    )
    svc, _ = service(dsn, parent_top_n=10, rerank_top_n=10)
    for t, word in (("t1", "mine"), ("t2", "theirs")):
        r = await svc.retrieve(Q, tenant_id=t, user_labels=STAFF, as_of=TODAY)
        assert r.passages and all(word in p.text for p in r.passages), t


# ---- RLS ----------------------------------------------------------------------------------
@asynccontextmanager
async def _raw_empty_guc(dsn: str) -> AsyncIterator[psycopg.AsyncConnection[dict[str, object]]]:
    """rag_app with the tenant GUC forced to '' (tx() refuses to do this on purpose)."""
    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as c:
        await c.execute("SET ROLE rag_app")
        await c.execute("SELECT set_config('app.tenant_id', '', true)")
        yield c  # type: ignore[misc]


async def test_rls_with_empty_string_guc_sees_no_real_tenant(dsn: str) -> None:
    docs, _ = build()
    seed(dsn, docs)
    async with _raw_empty_guc(dsn) as c:
        for stmt in (
            "SELECT count(*) AS n FROM chunks",
            "SELECT count(*) AS n FROM parent_chunks",
            "SELECT count(*) AS n FROM documents",
        ):
            cur = await c.execute(stmt)  # type: ignore[arg-type]
            assert (await cur.fetchone())["n"] == 0, stmt  # type: ignore[index]


# Closed by migration 0006: CHECK (tenant_id <> '') on every tenant-scoped table, so an empty
# tenant cannot be written even with the GUC forced to ''.
async def test_rag_app_cannot_plant_an_empty_string_tenant(dsn: str) -> None:
    seed(dsn, [Doc("p", "refund window x")])
    async with _raw_empty_guc(dsn) as c:
        with pytest.raises(psycopg.Error):
            await c.execute(
                "INSERT INTO parent_chunks (index_version, tenant_id, parent_id, doc_id, ordinal, "
                "text, token_count, acl_labels, doc_hash, span_start, span_end, effective_date, "
                "chunker_version) VALUES ('v1','','pe','de',0,'t',1,'{staff}','h',0,1,"
                "'2024-01-01','c1')"
            )


async def test_forged_guc_via_injected_parameter_cannot_switch_tenant(dsn: str) -> None:
    docs, _ = build()
    seed(dsn, docs)
    payloads = [
        "t1'); SELECT set_config('app.tenant_id','t2',true); --",
        "t1\"; SET app.tenant_id='t2'; --",
        "t1;SET LOCAL app.tenant_id='t2'",
    ]
    svc, _ = service(dsn, parent_top_n=10, rerank_top_n=10)
    for pay in payloads:
        r = await svc.retrieve(Q, tenant_id=pay, user_labels=frozenset(ALL), as_of=TODAY)
        assert r.passages == () and r.candidate_ids == ()
        for t in ("t1", "t2"):
            r = await svc.retrieve(pay, tenant_id=t, user_labels=frozenset(ALL), as_of=TODAY)
            assert all(p.parent_id.startswith(t) for p in r.passages)
    async with tx(dsn, role="rag_app", tenant_id="t1") as c:
        await c.execute("SELECT 1")
    async with tx(dsn, role="rag_app") as c:  # the GUC is transaction-local: next one has none
        cur = await c.execute("SELECT count(*) AS n FROM chunks")
        assert (await cur.fetchone())["n"] == 0  # type: ignore[index]


async def test_oversized_query_is_rejected_before_any_sql(dsn: str) -> None:
    from rag_platform.domain.errors import ValidationFailed

    seed(dsn, [Doc("x", "refund window x")])
    svc, _ = service(dsn)
    with pytest.raises(ValidationFailed):
        await svc.retrieve("a" * 20000, tenant_id="t1", user_labels=STAFF, as_of=TODAY)


# ---- child-only / parent-only violations: each predicate pair must be independently needed ---
_FAR = date(2030, 1, 1)
_PAIR_DOCS = [
    # child lacks nothing in labels but parent is stricter (parent-only violation)
    Doc("pl", "refund window pl", labels=("staff", "hr"), child_labels=("staff",)),
    # child stricter than parent (child-only violation)
    Doc("cl", "refund window cl", labels=("staff",), child_labels=("staff", "hr")),
    # child not yet effective / parent effective
    Doc("ce", "refund window ce", child_effective=_FAR),
    # parent not yet effective / child effective
    Doc("pe", "refund window pe", effective=_FAR, child_effective=D0),
    # child expired / parent live
    Doc("cx", "refund window cx", child_effective=D0, child_expires=date(2025, 1, 1)),
    # parent expired / child live
    Doc("px", "refund window px", expires=date(2025, 1, 1), child_effective=D0),
]
_PAIR_MUT = {
    "child_acl": "AND c.acl_labels <@ %(labels)s::text[]",
    "parent_acl": "AND p.acl_labels <@ %(labels)s::text[]",
    "child_eff": "AND c.effective_date <= %(as_of)s::date",
    "parent_eff": "AND p.effective_date <= %(as_of)s::date",
    "child_exp": "AND (c.expires_date IS NULL OR c.expires_date > %(as_of)s::date)",
    "parent_exp": "AND (p.expires_date IS NULL OR p.expires_date > %(as_of)s::date)",
}


def test_pair_docs_real_statement_returns_none_of_them(dsn: str) -> None:
    seed(dsn, _PAIR_DOCS)
    pids, kids = _run(dsn, HYBRID_SQL, _params("t1", ["staff"], TODAY))
    assert pids == set() and kids == set()


@pytest.mark.parametrize("name", sorted(_PAIR_MUT))
def test_each_child_and_parent_predicate_is_independently_necessary(dsn: str, name: str) -> None:
    seed(dsn, _PAIR_DOCS)
    old = _PAIR_MUT[name]
    assert old in HYBRID_SQL
    pids, _ = _run(dsn, HYBRID_SQL.replace(old, ""), _params("t1", ["staff"], TODAY))
    assert pids, f"no corpus case exercises {name}: leak tests cannot detect its removal"
