"""T-012 service edge probes with fakes (no database, no models)."""

from datetime import UTC, date, datetime

from rag_platform.adapters.embedders import BGE_QUERY_PREFIX, HashEmbedder
from rag_platform.adapters.fakes import FakeClock
from rag_platform.domain.ports import ScoredChunk
from rag_platform.services.retrieval.service import RetrievalConfig, RetrievalService
from tests.unit.test_retrieval_service import FakeSource, ScoreByLen, StubQE, chunk, parent

STAFF = frozenset({"staff"})


def _svc(src, rr, **cfg):  # type: ignore[no-untyped-def]
    clock = FakeClock(datetime(2026, 6, 1, tzinfo=UTC))
    return RetrievalService(src, StubQE(), rr, clock, RetrievalConfig(**cfg))


async def test_score_exactly_at_min_score_is_not_weak() -> None:
    src = FakeSource([ScoredChunk(chunk("a", "p1", "x"), 0.1)], {"p1": parent("p1")})
    r = await _svc(src, ScoreByLen({"a": 1.0}), min_score=1.0).retrieve(
        "q", tenant_id="t", user_labels=STAFF
    )
    assert r.status == "ok"
    r = await _svc(src, ScoreByLen({"a": 0.999999}), min_score=1.0).retrieve(
        "q", tenant_id="t", user_labels=STAFF
    )
    assert r.weak


async def test_weak_result_carries_best_score_and_candidate_ids_and_calls_reranker_once() -> None:
    src = FakeSource([ScoredChunk(chunk("a", "p1", "x"), 0.1)], {"p1": parent("p1")})
    rr = ScoreByLen({"a": -2.0})
    r = await _svc(src, rr, min_score=-1.0).retrieve("q", tenant_id="t", user_labels=STAFF)
    assert r.weak and r.top_score == -2.0 and r.candidate_ids == ("a",) and rr.calls == 1


async def test_rerank_keeps_only_top_n_children_before_collapse() -> None:
    kids = [ScoredChunk(chunk(f"c{i}", f"p{i}", f"t{i}"), 0.1) for i in range(8)]
    src = FakeSource(kids, {f"p{i}": parent(f"p{i}") for i in range(8)})
    rr = ScoreByLen({f"c{i}": float(i) for i in range(8)})
    r = await _svc(src, rr, rerank_top_n=2, parent_top_n=10).retrieve(
        "q", tenant_id="t", user_labels=STAFF
    )
    assert [p.parent_id for p in r.passages] == ["p7", "p6"]


async def test_explicit_as_of_is_passed_through_and_tenant_labels_unchanged() -> None:
    src = FakeSource([], {})
    await _svc(src, ScoreByLen({})).retrieve(
        "q", tenant_id="tx", user_labels=frozenset({"a"}), as_of=date(2020, 2, 29)
    )
    assert src.calls[0]["as_of"] == date(2020, 2, 29) and src.calls[0]["tenant_id"] == "tx"
    assert src.calls[0]["user_labels"] == frozenset({"a"})


async def test_hash_embedder_query_vs_passage_prefix_contract() -> None:
    emb = HashEmbedder()
    assert len(await emb.embed_query("hello")) == emb.dim
    assert BGE_QUERY_PREFIX.endswith(": ")
