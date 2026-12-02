"""Hybrid retrieval service: embed query, one SQL round trip, rerank, collapse to parents.

Flow: `embed_query` (bge prefix) -> `CandidateSource.fetch` (vector top-k + full-text top-k, RRF,
keep N, parents, all under tenant/ACL/as_of filters) -> dedupe identical child text -> rerank ->
keep the best `rerank_top_n` children -> weak check -> `collapse_to_parents` (at most
`parent_top_n` parents, packed under `token_budget`).

Weak: when no candidate survives or the best rerank score is below `min_score` the result has
status "weak" and no passages; the caller must refuse without calling any model. Retrieved text
is data; only ids and scores are logged, never query or passage text.
"""

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal

import structlog

from rag_platform.domain.errors import ValidationFailed
from rag_platform.domain.ports import (
    CandidateSource,
    Clock,
    ParentChunk,
    QueryEmbedder,
    Reranker,
    RetrievedPassage,
    ScoredChunk,
)
from rag_platform.services.ingest.injection import find_injection
from rag_platform.services.retrieval.collapse import collapse_to_parents

_log = structlog.get_logger(__name__)
_WS = re.compile(r"\s+")


@dataclass(frozen=True)
class RetrievalConfig:
    vector_top_k: int = 30
    text_top_k: int = 30
    rrf_k: int = 60
    rrf_keep: int = 20
    rerank_top_n: int = 5
    parent_top_n: int = 3
    token_budget: int = 4000  # D-27 (the ticket's first line says 3000; its last line wins)
    min_score: float = 0.0
    max_query_chars: int = 2000
    # Ranking-only penalty for chunks that look like injected instructions: they sort below
    # clean chunks of equal or slightly higher relevance (selection and parent order). The weak
    # check and logged scores use the real score; flagged chunks that match strongly still return.
    injection_demotion: float = 0.001
    hnsw_ef_search: int = 100


@dataclass(frozen=True)
class Source:
    """Citation fields of one returned parent (the generator builds citations from these)."""

    parent_id: str
    doc_id: str
    doc_version: int
    heading_path: tuple[str, ...]
    span: tuple[int, int]
    effective_date: date
    expires_date: date | None
    index_version: str


@dataclass(frozen=True)
class RetrievalResult:
    status: Literal["ok", "weak"]
    passages: tuple[RetrievedPassage, ...]
    sources: dict[str, Source]
    index_version: str | None
    top_score: float | None  # best reranked child score (None when nothing matched)
    candidate_ids: tuple[str, ...]  # fused child ids, RRF order (trace)

    @property
    def weak(self) -> bool:
        return self.status == "weak"


def _norm_hash(text: str) -> str:
    return hashlib.sha256(_WS.sub(" ", text).strip().lower().encode()).hexdigest()


def dedupe(candidates: Sequence[ScoredChunk]) -> list[ScoredChunk]:
    """Drop later children whose whitespace/case-normalised text equals an earlier child's."""
    seen: set[str] = set()
    out: list[ScoredChunk] = []
    for c in candidates:
        h = _norm_hash(c.chunk.text)
        if h not in seen:
            seen.add(h)
            out.append(c)
    return out


def _source(p: ParentChunk) -> Source:
    return Source(
        p.parent_id, p.doc_id, p.doc_version, p.heading_path, p.span, p.effective_date,
        p.expires_date, p.index_version,
    )  # fmt: skip


class RetrievalService:
    def __init__(
        self,
        source: CandidateSource,
        embedder: QueryEmbedder,
        reranker: Reranker,
        clock: Clock,
        config: RetrievalConfig | None = None,
    ) -> None:
        self._source = source
        self._embedder = embedder
        self._reranker = reranker
        self._clock = clock
        self._cfg = config or RetrievalConfig()

    @property
    def embedder_ref(self) -> tuple[str, str] | None:
        """(model id, version) of the query embedder, None when it does not declare a version."""
        v = getattr(self._embedder, "embedder_version", None)
        return (self._embedder.model_id, str(v)) if v is not None else None

    async def retrieve(
        self,
        query: str,
        *,
        tenant_id: str,
        user_labels: frozenset[str],
        as_of: date | None = None,
    ) -> RetrievalResult:
        cfg = self._cfg
        if not tenant_id.strip():
            raise ValidationFailed("tenant_id must not be empty")
        if not query.strip():
            raise ValidationFailed("query must not be empty")
        if "\x00" in query:
            raise ValidationFailed("query contains an invalid character")
        if len(query) > cfg.max_query_chars:
            raise ValidationFailed("query is too long")
        when = as_of or self._clock.now().date()
        embedding = await self._embedder.embed_query(query)
        cand = await self._source.fetch(
            query, embedding, tenant_id=tenant_id, user_labels=user_labels, as_of=when
        )
        ids = tuple(c.chunk.chunk_id for c in cand.children)
        pool = dedupe(cand.children)
        if not pool:
            return self._weak(cand.index_version, None, ids)
        ranked = await self._reranker.rerank(query, pool)
        flagged = {
            c.chunk.chunk_id: find_injection(c.chunk.text) is not None for c in ranked
        }  # data, never instructions: demote look-alikes
        top = sorted(
            ranked,
            key=lambda c: (
                -(c.score - (cfg.injection_demotion if flagged[c.chunk.chunk_id] else 0.0)),
                c.chunk.chunk_id,
            ),
        )[: cfg.rerank_top_n]  # selection also uses the demoted score
        best = max((c.score for c in ranked), default=None)  # real scores, before demotion
        if best is None or best < cfg.min_score:
            return self._weak(cand.index_version, best, ids)
        demoted = [  # ordering only: collapse ranks parents by score, the weak check already ran
            replace(c, score=max(0.0, c.score - cfg.injection_demotion))
            if flagged[c.chunk.chunk_id]
            else c
            for c in top
        ]
        passages = collapse_to_parents(
            demoted,
            cand.parents,
            user_labels=user_labels,
            top_n=cfg.parent_top_n,
            token_budget=cfg.token_budget,
        )
        if not passages:
            return self._weak(cand.index_version, best, ids)
        _log.info(
            "retrieval",
            status="ok",
            index_version=cand.index_version,
            candidates=len(ids),
            reranked=[(c.chunk.chunk_id, round(c.score, 4)) for c in top],
            parents=[p.parent_id for p in passages],
        )
        sources = {p.parent_id: _source(cand.parents[p.parent_id]) for p in passages}
        return RetrievalResult("ok", tuple(passages), sources, cand.index_version, best, ids)

    @staticmethod
    def _weak(version: str | None, best: float | None, ids: tuple[str, ...]) -> RetrievalResult:
        _log.info("retrieval", status="weak", index_version=version, candidates=len(ids), top=best)
        return RetrievalResult("weak", (), {}, version, best, ids)
