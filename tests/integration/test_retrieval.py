"""T-012: hybrid retrieval over real Postgres (one statement, rag_app under RLS, no models).

Skipped unless TEST_DATABASE_URL points at a throwaway Postgres with pgvector >= 0.8.
"""

import json
from collections.abc import Iterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

import psycopg
import pytest
from retrieval_helpers import (
    TODAY,
    CountingProvider,
    Doc,
    migrated_dsn,
    seed,
    service,
    set_live,
)

import rag_platform.adapters.sql_retrieval as sr
from rag_platform.domain.errors import ValidationFailed

pytestmark = pytest.mark.integration
STAFF = frozenset({"staff"})
SMOKE = Path(__file__).resolve().parents[2] / "evals/suites/smoke.jsonl"


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    yield from migrated_dsn(monkeypatch)


async def _ids(dsn: str, q: str, labels: frozenset[str] = STAFF, tenant: str = "t1") -> list[str]:
    svc, _ = service(dsn)
    r = await svc.retrieve(q, tenant_id=tenant, user_labels=labels, as_of=TODAY)
    return [p.parent_id for p in r.passages]


async def test_returns_parent_text_children_scores_and_citation_fields(dsn: str) -> None:
    seed(dsn, [
        Doc("p1", "The refund window is thirty days after purchase.",
            children=[("k1", "The refund window is thirty days."), ("k2", "after purchase.")]),
        Doc("p2", "Shipping takes five business days."),
    ])  # fmt: skip
    svc, rr = service(dsn)
    r = await svc.retrieve("refund window", tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert r.status == "ok" and rr.calls == 1
    top = r.passages[0]
    assert top.parent_id == "p1" and top.text.startswith("The refund window")  # parent, not child
    assert top.children[0].chunk_id == "k1" and top.children[0].score > 0
    src = r.sources["p1"]
    assert src.heading_path == ("Policy", "Section") and src.doc_version == 1
    assert src.index_version == "v1" and r.index_version == "v1"
    assert len(r.passages) <= 3 and "k1" in r.candidate_ids


async def test_exactly_one_statement_reads_the_index(
    dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seed(dsn, [Doc("p1", "refund window thirty days")])
    seen: list[str] = []
    real_tx = sr.tx

    class Spy:
        def __init__(self, conn: psycopg.AsyncConnection) -> None:  # type: ignore[type-arg]
            self._c = conn

        def pipeline(self):  # type: ignore[no-untyped-def]
            return self._c.pipeline()

        async def execute(self, query, params=None):  # type: ignore[no-untyped-def]
            seen.append(str(query))
            return await self._c.execute(query, params)

    @asynccontextmanager
    async def spy_tx(*a, **k):  # type: ignore[no-untyped-def]
        async with real_tx(*a, **k) as c:
            yield Spy(c)

    monkeypatch.setattr(sr, "tx", spy_tx)
    assert await _ids(dsn, "refund window") == ["p1"]
    reads = [s for s in seen if "chunks" in s]
    assert reads == [sr.HYBRID_SQL]  # one statement touches chunks and parent_chunks


async def test_tenant_isolation(dsn: str) -> None:
    seed(dsn, [
        Doc("a1", "refund window thirty days", tenant="t1"),
        Doc("b1", "refund window thirty days", tenant="t2"),
    ])  # fmt: skip
    assert await _ids(dsn, "refund window", tenant="t1") == ["a1"]
    assert await _ids(dsn, "refund window", tenant="t2") == ["b1"]
    assert await _ids(dsn, "refund window", tenant="t3") == []


async def test_acl_labels_subset_rule(dsn: str) -> None:
    seed(dsn, [
        Doc("pub", "refund window public", labels=("public",)),
        Doc("both", "refund window both", labels=("public", "staff")),
        Doc("mgr", "refund window manager", labels=("manager",)),
    ])  # fmt: skip
    got = await _ids(dsn, "refund window", frozenset({"public", "staff"}))
    assert set(got) == {"pub", "both"}
    assert await _ids(dsn, "refund window", frozenset({"public"})) == ["pub"]
    assert await _ids(dsn, "refund window", frozenset()) == []


async def test_empty_acl_labels_never_returned(dsn: str) -> None:
    seed(dsn, [
        Doc("open", "refund window open", labels=()),
        Doc("kid", "refund window kid", labels=("staff",), child_labels=()),
        Doc("ok", "refund window fine", labels=("staff",)),
    ])  # fmt: skip
    for labels in (frozenset(), STAFF, frozenset({"staff", "public", "x"})):
        got = await _ids(dsn, "refund window", labels)
        assert "open" not in got and "kid" not in got
    assert await _ids(dsn, "refund window") == ["ok"]


async def test_parent_acl_and_dates_are_authoritative(dsn: str) -> None:
    seed(dsn, [
        # child says staff/valid, parent says manager: the parent's ACL wins
        Doc("pacl", "refund window one", labels=("manager",), child_labels=("staff",)),
        # child looks valid, parent expired before as_of
        Doc("pexp", "refund window two", expires=date(2025, 1, 1),
            child_effective=date(2024, 1, 1), child_expires=date(2030, 1, 1)),
        # parent not yet effective
        Doc("pfut", "refund window three", effective=date(2027, 1, 1),
            child_effective=date(2024, 1, 1), child_expires=date(2030, 1, 1)),
        Doc("good", "refund window four", expires=date(2026, 6, 2)),
    ])  # fmt: skip
    assert await _ids(dsn, "refund window") == ["good"]
    svc, _ = service(dsn)
    r = await svc.retrieve(
        "refund window", tenant_id="t1", user_labels=STAFF, as_of=date(2026, 6, 2)
    )
    assert r.passages == ()  # expires_date is exclusive


async def test_superseded_version_dates(dsn: str) -> None:
    seed(dsn, [
        Doc("v1", "daily limit 600 dollars", expires=date(2024, 7, 1), doc_id="d"),
        Doc("v2", "daily limit 900 dollars", effective=date(2024, 7, 1), doc_id="d"),
    ])  # fmt: skip
    svc, _ = service(dsn)
    old = await svc.retrieve(
        "daily limit", tenant_id="t1", user_labels=STAFF, as_of=date(2024, 6, 1)
    )
    new = await svc.retrieve(
        "daily limit", tenant_id="t1", user_labels=STAFF, as_of=date(2024, 7, 1)
    )
    assert [p.parent_id for p in old.passages] == ["v1"]
    assert [p.parent_id for p in new.passages] == ["v2"]


async def test_reads_live_alias_only(dsn: str) -> None:
    seed(dsn, [
        Doc("old", "refund window old", version="v1"),
        Doc("new", "refund window new", version="v2"),
    ], live="v1")  # fmt: skip
    assert await _ids(dsn, "refund window") == ["old"]
    with psycopg.connect(dsn) as c:
        set_live(c, "v2")
    assert await _ids(dsn, "refund window") == ["new"]


async def test_no_alias_is_weak_and_empty(dsn: str) -> None:
    seed(dsn, [Doc("p1", "refund window")], live=None)
    svc, rr = service(dsn)
    r = await svc.retrieve("refund window", tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert r.weak and r.index_version is None and rr.calls == 0


async def test_weak_below_min_score_makes_no_model_call(dsn: str) -> None:
    seed(dsn, [Doc("p1", "Shipping takes five business days.")])
    model = CountingProvider()
    svc, _ = service(dsn, min_score=1.0)
    r = await svc.retrieve("zebra quantum", tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert r.weak and r.passages == () and r.sources == {}
    assert r.top_score == 0.0
    if not r.weak:  # the caller's pattern: only an ok result may reach a model
        await model.complete("x", max_tokens=1)
    assert model.calls == 0


async def test_hostile_queries_do_not_break_the_statement(dsn: str) -> None:
    seed(dsn, [Doc("p1", "refund window thirty days")])
    svc, _ = service(dsn)
    for q in ['"unbalanced OR -', "'; --", "a & | ! ( ", "ünïcode 退款 ‮", "%s %(x)s"]:
        await svc.retrieve(q, tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    with pytest.raises(ValidationFailed):
        await svc.retrieve("   ", tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    with pytest.raises(ValidationFailed):
        await svc.retrieve("x" * 5000, tenant_id="t1", user_labels=STAFF, as_of=TODAY)


async def test_collapse_limits_parents_and_dedupes_text(dsn: str) -> None:
    docs = [Doc(f"p{i}", f"refund window rule {i}") for i in range(6)]
    docs.append(Doc("dup", "refund window rule 0"))  # same text as p0: deduped before rerank
    seed(dsn, docs)
    svc, _ = service(dsn)
    r = await svc.retrieve("refund window rule", tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert len(r.passages) == 3
    assert not {"p0", "dup"} <= {p.parent_id for p in r.passages}


async def test_budget_packs_parents(dsn: str) -> None:
    long = " ".join(["refund window"] + [f"w{i}" for i in range(300)])
    seed(dsn, [Doc("p1", long), Doc("p2", long + " more")])
    svc, _ = service(dsn, token_budget=100)
    r = await svc.retrieve("refund window", tenant_id="t1", user_labels=STAFF, as_of=TODAY)
    assert sum(p.token_count for p in r.passages) <= 100 and r.passages[0].truncated


async def test_recall_at_5_on_smoke_suite(dsn: str) -> None:
    """Mechanism check on the 3 answerable smoke items. NOT the T-012 tune-split measurement."""
    rows = [json.loads(x) for x in SMOKE.read_text().splitlines()]
    items = [r for r in rows if r["class"] == "answerable"]
    docs: dict[tuple[str, str], Doc] = {}
    for r in items:
        for ch in r["chunks"]:
            docs[(r["tenant"], ch["id"])] = Doc(
                f"p-{ch['id']}", ch["text"], tenant=r["tenant"], children=[(ch["id"], ch["text"])]
            )
    seed(dsn, list(docs.values()))
    hit = 0
    for r in items:
        svc, _ = service(dsn)
        res = await svc.retrieve(
            r["question"], tenant_id=r["tenant"], user_labels=STAFF, as_of=TODAY
        )
        got = {m.chunk_id for p in res.passages for m in p.children}
        hit += set(r["gold_chunk_ids"]) <= got
    recall = hit / len(items)
    print(f"smoke recall@5 = {recall:.2f} on {len(items)} items")
    assert recall >= 0.85
