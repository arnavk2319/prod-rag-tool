"""Retrieval before/after table for the embedder backends: `python -m evals.backend_compare`.

Runs the real `RetrievalService` with the production adapters of each backend (`hash` = hash-384-v1
plus the lexical reranker, `fastembed` = bge-small plus the cross-encoder) over the golden corpus,
with the same in-memory candidate source (vector top-k and text top-k fused by RRF, under the same
tenant/ACL/date predicates). Same code, same split, only the backend differs.

Offline by construction: the fastembed backend loads models with `local_files_only`; when they are
not in the cache the run prints the exact command to fetch them and exits 3 without numbers.
Nothing here downloads a model. The golden set is read, never written.
"""

import argparse
import asyncio
import json
import math
import sys
from collections.abc import Callable, Sequence
from datetime import date
from pathlib import Path
from typing import Any

from structlog.testing import capture_logs

from evals.lib import REPO_ROOT, golden_dir
from evals.metrics_leak import InMemorySource, Rec
from evals.metrics_retrieval import (
    Corpus,
    GoldCase,
    _Clock,
    aggregate,
    load_cases,
    load_corpus,
    ranked_children,
    read_min_score,
    retrieve,
    score_case,
    select_split,
    terms,
)
from rag_platform.adapters.embedders import (
    FASTEMBED_EMBED_MODEL,
    FASTEMBED_RERANK_MODEL,
    LEXICAL_RERANKER_ID,
    build_embedder,
    build_reranker,
)
from rag_platform.domain.ports import CandidateSet, QueryEmbedder, Reranker, ScoredChunk
from rag_platform.services.retrieval.service import RetrievalConfig, RetrievalService
from rag_platform.settings import Settings

BACKENDS = ("hash", "fastembed")
# The ten in-scope questions of the real-model round (R4-12); the three misses are called out.
ROUND4_CASES = (
    "fac-01", "fac-03", "num-01", "num-03", "mul-01",
    "mul-03", "sta-01", "sta-05", "inj-07", "inj-01",
)  # fmt: skip
MISSES = ("num-01", "sta-01", "inj-07")
EXIT_PENDING = 3
RRF_K = 60


def cache_command() -> str:
    return (
        "FASTEMBED_CACHE_PATH=<cache dir> uv run python -c "
        '"from rag_platform.adapters.embedders import warm_up_models; warm_up_models()"'
        "   # downloads about 220 MB once, needs network; then re-run this module"
    )


def models_cached() -> bool:
    """True when both models load with local files only (never downloads)."""
    try:
        from fastembed import TextEmbedding
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        from rag_platform.adapters.embedders import _cache_dir

        TextEmbedding(FASTEMBED_EMBED_MODEL, cache_dir=_cache_dir(), local_files_only=True)
        TextCrossEncoder(FASTEMBED_RERANK_MODEL, cache_dir=_cache_dir(), local_files_only=True)
    except Exception:  # noqa: BLE001 - any failure means "not available offline"
        return False
    return True


def _cosine(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))  # both L2-normalised


class HybridMemorySource(InMemorySource):
    """Filters like the SQL (tenant, ACL, dates via InMemorySource), then ranks like it: vector
    top-k and text top-k fused with RRF, keep N. Chunk vectors come from the backend's embedder."""

    def __init__(
        self, corpus: Sequence[Rec], vectors: dict[str, tuple[float, ...]], cfg: RetrievalConfig
    ) -> None:
        # every eligible chunk "matches" the base filter; ranking happens in fetch below
        super().__init__(corpus, tokenize=lambda _t: {"*"})
        self._vectors, self._cfg = vectors, cfg
        self._texts = {r.chunk_id: terms(r.text) for r in corpus}

    async def fetch(
        self,
        query: str,
        embedding: Sequence[float],
        *,
        tenant_id: str,
        user_labels: frozenset[str],
        as_of: date,
    ) -> CandidateSet:
        base = await super().fetch(
            query, embedding, tenant_id=tenant_id, user_labels=user_labels, as_of=as_of
        )
        qwords = terms(query)
        pool = [c.chunk.chunk_id for c in base.children]
        vec = sorted(pool, key=lambda i: (-_cosine(embedding, self._vectors[i]), i))
        vec = vec[: self._cfg.vector_top_k]
        txt = [(len(qwords & self._texts[i]), i) for i in pool if qwords & self._texts[i]]
        txt = sorted(txt, key=lambda t: (-t[0], t[1]))[: self._cfg.text_top_k]
        fused: dict[str, float] = {}
        for rank, cid in enumerate(vec, 1):
            fused[cid] = fused.get(cid, 0.0) + 1 / (RRF_K + rank)
        for rank, (_, cid) in enumerate(txt, 1):
            fused[cid] = fused.get(cid, 0.0) + 1 / (RRF_K + rank)
        by_id = {c.chunk.chunk_id: c for c in base.children}
        keep = sorted(fused, key=lambda i: (-fused[i], i))[: self._cfg.rrf_keep]
        kids = tuple(ScoredChunk(by_id[i].chunk, fused[i]) for i in keep)
        return CandidateSet(base.index_version, kids, base.parents)


class Backend:
    """One backend's production adapters, built through the same factories the API uses."""

    def __init__(self, name: str) -> None:
        if name not in BACKENDS:
            raise ValueError(f"unknown backend {name!r}")
        self.name = name
        s = Settings(_env_file=None, embedding_backend=name)
        self.embedder: QueryEmbedder = build_embedder(s)
        self.reranker: Reranker = build_reranker(s)
        self.reranker_id = FASTEMBED_RERANK_MODEL if name == "fastembed" else LEXICAL_RERANKER_ID


def run_backend(
    backend: Backend, corpus: Corpus, cases: Sequence[GoldCase], min_score: float
) -> dict[str, dict[str, Any]]:
    """Per-case results (metrics_retrieval.score_case) plus `ranks` of every gold chunk."""
    cfg = RetrievalConfig(min_score=min_score)
    parent_of = {r.chunk_id: r.parent_id for r in corpus.recs}
    texts = {r.chunk_id: r.text for r in corpus.recs}

    async def go() -> dict[str, dict[str, Any]]:
        vecs = await backend.embedder.embed([r.text for r in corpus.recs])
        vectors = {r.chunk_id: v for r, v in zip(corpus.recs, vecs, strict=True)}
        svc = RetrievalService(
            HybridMemorySource(corpus.recs, vectors, cfg),
            backend.embedder,
            backend.reranker,
            _Clock(),
            cfg,
        )
        out: dict[str, dict[str, Any]] = {}
        for c in cases:
            res = await retrieve(svc, corpus, c)
            row = score_case(c, res, parent_of, texts)
            ranked = ranked_children(res)
            row["ranks"] = {
                g: (ranked.index(g) + 1 if g in ranked else None) for g in c.gold_chunks
            }
            row["top_score"] = res.top_score
            out[c.id] = row
        return out

    with capture_logs():
        return asyncio.run(go())


def decision_accuracy_for(
    backend: Backend, corpus: Corpus, cases: Sequence[GoldCase], min_score: float
) -> tuple[float, int, int]:
    """Balanced accuracy of the retrieval decision (same definition as evals.tune_rerank)."""
    res = run_backend(backend, corpus, cases, min_score)
    ans = [res[c.id] for c in cases if c.gold_chunks]
    abst = [res[c.id] for c in cases if not c.gold_chunks]
    a = sum((not r["weak"]) and bool(r["hit5"]) for r in ans) / len(ans) if ans else 1.0
    b = sum(bool(r["weak"]) for r in abst) / len(abst) if abst else 1.0
    return (a + b) / 2, len(ans), len(abst)


def _fmt(x: float | None) -> str:
    return "-" if x is None or (isinstance(x, float) and math.isnan(x)) else f"{x:.3f}"


def metrics_table(results: dict[str, dict[str, dict[str, Any]]], cases: Sequence[GoldCase]) -> str:
    names = list(results)
    lines = [f"| metric | {' | '.join(names)} |", "| --- |" + " --- |" * len(names)]
    aggs = {n: aggregate(cases, results[n]) for n in names}
    rows = (
        ("recall_at_5", "recall_at_5"),
        ("hit_at_5", "hit_at_5"),
        ("mrr", "mrr"),
        ("ndcg_at_10", "ndcg_at_10"),
        ("false_weak_rate", "false_weak_rate"),
        ("abstain on out_of_scope", "weak_recall_out_of_scope"),
    )
    for label, key in rows:
        lines.append(f"| {label} | {' | '.join(_fmt(aggs[n][key]) for n in names)} |")
    return "\n".join(lines)


def ranks_table(results: dict[str, dict[str, dict[str, Any]]], cases: Sequence[GoldCase]) -> str:
    names = list(results)
    lines = [f"| case (gold chunk) | {' | '.join(names)} |", "| --- |" + " --- |" * len(names)]
    for c in cases:
        for g in c.gold_chunks:
            mark = " (R4 miss)" if c.id in MISSES else ""
            ranks = (str(results[n][c.id]["ranks"][g] or "not returned") for n in names)
            lines.append(f"| {c.id}{mark} ({g}) | {' | '.join(ranks)} |")
    return "\n".join(lines)


def compare(
    root: Path, backends: Sequence[str], split: str, factory: Callable[[str], Backend] = Backend
) -> dict[str, Any]:
    gold = golden_dir(root)
    corpus = load_corpus(gold / "corpus.yaml")
    all_cases = load_cases(gold / "smoke.yaml", corpus)
    cases = all_cases if split == "all" else select_split(all_cases, split)
    ids = {c.id for c in cases}
    rank_cases = [c for c in all_cases if c.id in ROUND4_CASES]  # ranks use the round-4 ten
    results: dict[str, dict[str, dict[str, Any]]] = {}
    rank_rows: dict[str, dict[str, dict[str, Any]]] = {}
    for name in backends:
        b = factory(name)
        min_score, _ = read_min_score(root, b.reranker_id)
        results[name] = run_backend(b, corpus, cases, min_score)
        rank_rows[name] = run_backend(b, corpus, rank_cases, -1e9)  # ranking only, nothing weak
    out = [metrics_table(results, cases), "", "rank of each gold chunk (min_score off):"]
    out.append(ranks_table(rank_rows, rank_cases))
    return {"split": split, "n_cases": len(ids), "text": "\n".join(out), "results": results}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="evals.backend_compare")
    ap.add_argument("--root", type=Path, default=REPO_ROOT)
    ap.add_argument("--backend", choices=(*BACKENDS, "both"), default="both")
    ap.add_argument("--split", choices=("gate", "tune", "all"), default="gate")
    args = ap.parse_args(argv)
    names = list(BACKENDS) if args.backend == "both" else [args.backend]
    if "fastembed" in names and not models_cached():
        sys.stdout.write(
            "PENDING: the fastembed models are not in the local cache; nothing was downloaded.\n"
            f"Run once: {cache_command()}\n"
        )
        return EXIT_PENDING
    rep = compare(args.root, names, args.split)
    sys.stdout.write(f"split={rep['split']} cases={rep['n_cases']}\n{rep['text']}\n")
    sys.stdout.write(json.dumps({"backends": names}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
