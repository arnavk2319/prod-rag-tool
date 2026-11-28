"""T-012 service logic with a fake candidate source (no database, no models)."""

from dataclasses import replace
from datetime import UTC, date, datetime

import pytest

from rag_platform.adapters.embedders import BGE_QUERY_PREFIX
from rag_platform.adapters.fakes import FakeClock
from rag_platform.domain.errors import ValidationFailed
from rag_platform.domain.ports import CandidateSet, Chunk, ParentChunk, ScoredChunk
from rag_platform.retrieval_settings import RetrievalSettings, build_retrieval_config
from rag_platform.services.retrieval.service import RetrievalConfig, RetrievalService, dedupe

STAFF = frozenset({"staff"})


def chunk(cid: str, pid: str, text: str) -> Chunk:
    return Chunk(cid, f"d-{pid}", "t", text, (), STAFF, "v1", "m", "c1", pid, (0, len(text)))


def parent(pid: str, text: str = "parent text") -> ParentChunk:
    return ParentChunk(pid, f"d-{pid}", "t", text, STAFF, "v1", "c1", 0, 5, "h", date(2024, 1, 1))


class StubQE:
    model_id = "stub"
    dim = 3

    def __init__(self) -> None:
        self.queries: list[str] = []
        self.passages = 0

    async def embed(self, texts):  # type: ignore[no-untyped-def]
        self.passages += 1
        return [(0.0, 0.0, 0.0)] * len(texts)

    async def embed_query(self, text: str) -> tuple[float, ...]:
        self.queries.append(BGE_QUERY_PREFIX + text)  # stands in for the real prefixing adapter
        return (0.0, 0.0, 0.0)


class FakeSource:
    def __init__(self, kids: list[ScoredChunk], parents: dict[str, ParentChunk]) -> None:
        self.cs = CandidateSet("v1", tuple(kids), parents)
        self.calls: list[dict[str, object]] = []

    async def fetch(self, query, embedding, **kw):  # type: ignore[no-untyped-def]
        self.calls.append({"query": query, **kw})
        return self.cs


class ScoreByLen:
    def __init__(self, scores: dict[str, float]) -> None:
        self.scores, self.calls = scores, 0

    async def rerank(self, query, candidates):  # type: ignore[no-untyped-def]
        self.calls += 1
        return [replace(c, score=self.scores[c.chunk.chunk_id]) for c in candidates]


def svc(src, rr, **cfg):  # type: ignore[no-untyped-def]
    emb = StubQE()
    clock = FakeClock(datetime(2026, 6, 1, tzinfo=UTC))
    return RetrievalService(src, emb, rr, clock, RetrievalConfig(**cfg)), emb


async def test_query_embedded_with_query_method_and_clock_as_of() -> None:
    src = FakeSource([ScoredChunk(chunk("a", "p1", "x"), 0.1)], {"p1": parent("p1")})
    s, emb = svc(src, ScoreByLen({"a": 1.0}))
    await s.retrieve("hello", tenant_id="t", user_labels=STAFF)
    assert emb.queries == [BGE_QUERY_PREFIX + "hello"] and emb.passages == 0
    assert src.calls[0]["as_of"] == date(2026, 6, 1)


async def test_collapse_best_child_and_top_n() -> None:
    kids = [ScoredChunk(chunk(f"c{i}", f"p{i % 4}", f"t{i}"), 0.1) for i in range(8)]
    src = FakeSource(kids, {f"p{i}": parent(f"p{i}") for i in range(4)})
    scores = {f"c{i}": float(i) for i in range(8)}
    s, _ = svc(src, ScoreByLen(scores), parent_top_n=2, rerank_top_n=5)
    r = await s.retrieve("q", tenant_id="t", user_labels=STAFF)
    assert [p.parent_id for p in r.passages] == ["p3", "p2"]  # c7, c6 are the best children
    assert r.top_score == 7.0 and r.status == "ok"


async def test_weak_when_below_threshold_or_empty() -> None:
    src = FakeSource([ScoredChunk(chunk("a", "p1", "x"), 0.1)], {"p1": parent("p1")})
    s, _ = svc(src, ScoreByLen({"a": 0.5}), min_score=1.0)
    r = await s.retrieve("q", tenant_id="t", user_labels=STAFF)
    assert r.weak and r.passages == () and r.top_score == 0.5
    rr = ScoreByLen({})
    s, _ = svc(FakeSource([], {}), rr)
    assert (await s.retrieve("q", tenant_id="t", user_labels=STAFF)).weak and rr.calls == 0


async def test_input_validation() -> None:
    s, _ = svc(FakeSource([], {}), ScoreByLen({}), max_query_chars=10)
    with pytest.raises(ValidationFailed):
        await s.retrieve(" ", tenant_id="t", user_labels=STAFF)
    with pytest.raises(ValidationFailed):
        await s.retrieve("x" * 11, tenant_id="t", user_labels=STAFF)


def test_dedupe_normalises_whitespace_and_case() -> None:
    a, b, c = (ScoredChunk(chunk(i, "p", t), 1.0) for i, t in
               (("a", "Hello  World"), ("b", "hello world"), ("c", "other")))  # fmt: skip
    assert [x.chunk.chunk_id for x in dedupe([a, b, c])] == ["a", "c"]


def test_config_defaults_match_the_ticket(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("CONTEXT_TOKEN_BUDGET", "PARENT_TOP_N", "RERANK_MIN_SCORE"):
        monkeypatch.delenv(k, raising=False)
    from rag_platform.chunk_settings import get_chunk_settings
    from rag_platform.retrieval_settings import get_retrieval_settings
    from rag_platform.settings import get_settings

    for f in (get_chunk_settings, get_retrieval_settings, get_settings):
        f.cache_clear()
    c = build_retrieval_config()
    assert (c.vector_top_k, c.text_top_k, c.rrf_k, c.rrf_keep, c.rerank_top_n) == (
        30,
        30,
        60,
        20,
        5,
    )
    assert (c.parent_top_n, c.token_budget) == (3, 4000)
    with pytest.raises(ValueError, match="RRF_KEEP"):
        RetrievalSettings(retrieval_rrf_keep=3, retrieval_rerank_top_n=5)


def _labelled(
    cid: str, pid: str, child: set[str], par: set[str]
) -> tuple[ScoredChunk, ParentChunk]:
    c = replace(chunk(cid, pid, "x"), acl_labels=frozenset(child))
    return ScoredChunk(c, 1.0), replace(parent(pid), acl_labels=frozenset(par))


def _collapse(hits, parents, user):  # type: ignore[no-untyped-def]
    from rag_platform.services.retrieval.collapse import collapse_to_parents

    return collapse_to_parents(
        hits, parents, user_labels=frozenset(user), top_n=3, token_budget=1000
    )


def test_collapse_keeps_different_but_permitted_child_and_parent_labels() -> None:
    h, p = _labelled("c", "p", {"staff"}, {"staff", "public"})
    assert [x.parent_id for x in _collapse([h], {"p": p}, {"staff", "public"})] == ["p"]


def test_collapse_drops_label_outside_user_labels_even_if_sql_returned_it() -> None:
    h, p = _labelled("c", "p", {"staff"}, {"staff", "secret"})
    assert _collapse([h], {"p": p}, {"staff", "public"}) == []  # parent label not held
    h, p = _labelled("c", "p", {"staff", "secret"}, {"staff"})
    assert _collapse([h], {"p": p}, {"staff"}) == []  # child label not held


def test_collapse_fails_closed_on_empty_labels() -> None:
    h, p = _labelled("c", "p", {"staff"}, {"staff"})
    assert _collapse([h], {"p": p}, set()) == []  # unknown user labels
    h, p = _labelled("c", "p", set(), {"staff"})
    assert _collapse([h], {"p": p}, {"staff"}) == []
    h, p = _labelled("c", "p", {"staff"}, set())
    assert _collapse([h], {"p": p}, {"staff"}) == []
