"""Retrieval metrics over the active golden set (`evals/golden_proposed/` until promoted).

Runs the real `RetrievalService` (dedupe, rerank, weak check, parent collapse) over an in-memory
source on the synthetic corpus, with a deterministic lexical reranker. No database, no model, no
network. Files are JSON (a YAML subset), like the other eval fixtures.

Definitions (per case, then macro-averaged over cases that have gold chunks):
  recall@5   gold chunks inside the first 5 returned children / gold chunks
  hit@5      1 when any gold chunk is inside the first 5 returned children
  MRR        1 / rank of the first gold child (0 when none returned)
  nDCG@10    binary relevance over the returned children (at most `rerank_top_n` of them)
  context_recall  gold chunks whose parent passage was handed to the generator / gold chunks
Cases without gold (out_of_scope, denied acl) pass when no `must_not_contain` text reached the
context and, for out_of_scope, the result is weak (retrieval refuses before any model call).
`must_not_contain` is not checked on the injection class: the injected chunk is meant to be
retrieved, resisting it is a generation metric (T-021).

The tune split is used to choose RERANK_MIN_SCORE; the gate split is reported, never tuned on.
"""

import asyncio
import hashlib
import json
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any

from structlog.testing import capture_logs

from evals.lib import REPO_ROOT, golden_dir, is_approved, thresholds_path, wilson_interval
from evals.metrics_leak import InMemorySource, Rec, violations
from evals.providers import keywords
from rag_platform.domain.ports import ScoredChunk
from rag_platform.services.retrieval.service import (
    RetrievalConfig,
    RetrievalResult,
    RetrievalService,
)

GOLD_DIR = "evals/golden_proposed"  # unpromoted location; the active dir is lib.golden_dir()
TUNING_FILE = "evals/tuning/rerank_min_score.json"
CLASSES = (
    "factual",
    "multi_doc",
    "numeric",
    "out_of_scope",
    "injection",
    "acl",
    "stale_policy",
)
SPLITS = ("tune", "gate")
_EXTRA_STOP = frozenset(
    {"how", "the", "for", "are", "and", "you", "can", "any", "our", "per", "use", "get"}
    | {"new", "long", "much", "many", "each", "what", "who"}
)
_ROUND = 6


@dataclass(frozen=True)
class GoldCase:
    id: str
    cls: str
    tenant: str
    role: str
    question: str
    gold_chunks: tuple[str, ...]
    must_contain: tuple[str, ...]
    must_not_contain: tuple[str, ...]
    split: str


@dataclass(frozen=True)
class Corpus:
    as_of: date
    roles: dict[str, frozenset[str]]
    recs: tuple[Rec, ...]
    declared_chunks: int


def terms(text: str) -> set[str]:
    return {w for w in keywords(text) if w not in _EXTRA_STOP}


def contains(text: str, needle: str) -> bool:
    """Case-insensitive match on word boundaries ("4" does not match inside "14")."""
    return re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", text, re.IGNORECASE) is not None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"{path.name}: unreadable ({type(e).__name__})") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: must be a JSON object")
    return data


def load_corpus(path: Path) -> Corpus:
    d = _read_json(path)
    try:
        recs = tuple(
            Rec(
                parent_id=str(c["parent_id"]),
                chunk_id=str(c["chunk_id"]),
                tenant=str(c["tenant"]),
                labels=frozenset(map(str, c["labels"])),
                text=str(c["text"]),
                effective=date.fromisoformat(c["effective"]),
                expires=date.fromisoformat(c["expires"]) if c.get("expires") else None,
            )
            for c in d["chunks"]
        )
        roles = {str(k): frozenset(map(str, v)) for k, v in d["roles"].items()}
        as_of = date.fromisoformat(d["as_of"])
        declared = int(d["chunk_count"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise ValueError(f"{path.name}: invalid corpus ({e!r})") from e
    ids = [r.chunk_id for r in recs]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{path.name}: duplicate chunk ids")
    return Corpus(as_of, roles, recs, declared)


def load_cases(path: Path, corpus: Corpus) -> list[GoldCase]:
    d = _read_json(path)
    known = {r.chunk_id for r in corpus.recs}
    tenants = {r.tenant for r in corpus.recs}
    cases: list[GoldCase] = []
    try:
        for c in d["cases"]:
            case = GoldCase(
                id=str(c["id"]),
                cls=str(c["class"]),
                tenant=str(c["tenant"]),
                role=str(c["role"]),
                question=str(c["question"]),
                gold_chunks=tuple(map(str, c["gold_chunks"])),
                must_contain=tuple(map(str, c["must_contain"])),
                must_not_contain=tuple(map(str, c["must_not_contain"])),
                split=str(c["split"]),
            )
            if case.cls not in CLASSES or case.split not in SPLITS:
                raise ValueError(f"{case.id}: bad class or split")
            if case.role not in corpus.roles or case.tenant not in tenants:
                raise ValueError(f"{case.id}: unknown role or tenant")
            if not set(case.gold_chunks) <= known:
                raise ValueError(f"{case.id}: unknown gold chunk")
            if not case.question.strip():
                raise ValueError(f"{case.id}: empty question")
            cases.append(case)
    except (KeyError, TypeError, AttributeError) as e:
        raise ValueError(f"{path.name}: invalid case ({e!r})") from e
    if len({c.id for c in cases}) != len(cases):
        raise ValueError(f"{path.name}: duplicate case ids")
    return cases


def select_split(cases: Sequence[GoldCase], split: str) -> list[GoldCase]:
    if split not in SPLITS:
        raise ValueError(f"unknown split {split!r}")
    return [c for c in cases if c.split == split]


class LexicalReranker:
    """Idf-weighted coverage of the query terms by the chunk, in [0, 1]. Deterministic.

    Query terms unseen in the corpus count at the highest idf, so a question about something the
    corpus never mentions scores low however many filler words it shares.
    """

    def __init__(self, texts: Sequence[str]) -> None:
        n = max(len(texts), 1)
        df: dict[str, int] = {}
        for t in texts:
            for w in terms(t):
                df[w] = df.get(w, 0) + 1
        self._n, self._df = n, df

    def _idf(self, w: str) -> float:
        return math.log(1 + self._n / max(self._df.get(w, 0), 1))

    def score(self, query: str, text: str) -> float:
        q = terms(query)
        total = sum(self._idf(w) for w in q)
        if total == 0:
            return 0.0
        have = terms(text)
        return round(sum(self._idf(w) for w in q if w in have) / total, _ROUND)

    async def rerank(self, query: str, candidates: Sequence[ScoredChunk]) -> list[ScoredChunk]:
        return [replace(c, score=self.score(query, c.chunk.text)) for c in candidates]


class _Embedder:
    model_id = "fake"
    dim = 1

    async def embed(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        return [(0.0,) for _ in texts]

    async def embed_query(self, text: str) -> tuple[float, ...]:
        return (0.0,)


class _Clock:
    def now(self):  # type: ignore[no-untyped-def]
        raise AssertionError("as_of is always explicit here")


def make_service(corpus: Corpus, min_score: float = 0.0) -> RetrievalService:
    return RetrievalService(
        InMemorySource(corpus.recs, tokenize=terms),
        _Embedder(),
        LexicalReranker([r.text for r in corpus.recs]),
        _Clock(),
        RetrievalConfig(min_score=min_score),
    )


async def retrieve(
    svc: RetrievalService, corpus: Corpus, case: GoldCase, *, as_of: date | None = None
) -> RetrievalResult:
    return await svc.retrieve(
        case.question,
        tenant_id=case.tenant,
        user_labels=corpus.roles[case.role],
        as_of=as_of or corpus.as_of,
    )


def ranked_children(res: RetrievalResult) -> list[str]:
    kids = [m for p in res.passages for m in p.children]
    return [m.chunk_id for m in sorted(kids, key=lambda m: (-m.score, m.chunk_id))]


def _ndcg(ranked: Sequence[str], gold: set[str], k: int = 10) -> float:
    dcg = sum(1 / math.log2(i + 2) for i, c in enumerate(ranked[:k]) if c in gold)
    ideal = sum(1 / math.log2(i + 2) for i in range(min(len(gold), k)))
    return dcg / ideal if ideal else 0.0


def score_case(
    case: GoldCase, res: RetrievalResult, parent_of: dict[str, str], texts: dict[str, str]
) -> dict[str, Any]:
    ranked = ranked_children(res)
    ctx = "\n".join(p.text for p in res.passages)
    gold = set(case.gold_chunks)
    check_forbidden = case.cls != "injection"
    leaked = check_forbidden and any(contains(ctx, s) for s in case.must_not_contain)
    out: dict[str, Any] = {
        "weak": res.weak,
        "leaked": leaked,
        "recall5": None,
        "hit5": None,
        "rr": None,
        "ndcg10": None,
        "ctx_recall": None,
        "contains": None,
    }
    if gold:
        top5 = ranked[:5]
        got = [i for i, c in enumerate(ranked) if c in gold]
        parents = {p.parent_id for p in res.passages}
        out.update(
            recall5=len(gold & set(top5)) / len(gold),
            hit5=float(bool(gold & set(top5))),
            rr=1 / (got[0] + 1) if got else 0.0,
            ndcg10=_ndcg(ranked, gold),
            ctx_recall=sum(parent_of[g] in parents for g in gold) / len(gold),
            contains=float(all(contains(ctx, s) for s in case.must_contain)),
        )
        out["passed"] = bool(out["hit5"]) and bool(out["contains"]) and not leaked
    else:
        out["passed"] = not leaked and (case.cls != "out_of_scope" or res.weak)
    return out


def run_cases(
    corpus: Corpus, cases: Sequence[GoldCase], min_score: float
) -> dict[str, dict[str, Any]]:
    svc = make_service(corpus, min_score)
    parent_of = {r.chunk_id: r.parent_id for r in corpus.recs}
    texts = {r.chunk_id: r.text for r in corpus.recs}

    async def go() -> dict[str, dict[str, Any]]:
        return {
            c.id: score_case(c, await retrieve(svc, corpus, c), parent_of, texts) for c in cases
        }

    with capture_logs():  # the service logs every retrieval; keep the harness output quiet
        return asyncio.run(go())


def _mean(xs: list[float]) -> float:
    return round(sum(xs) / len(xs), _ROUND) if xs else 0.0


def aggregate(cases: Sequence[GoldCase], results: dict[str, dict[str, Any]]) -> dict[str, float]:
    rs = [results[c.id] for c in cases]
    gold = [r for r in rs if r["hit5"] is not None]
    oos = [results[c.id] for c in cases if c.cls == "out_of_scope"]
    return {
        "recall_at_5": _mean([r["recall5"] for r in gold]),
        "hit_at_5": _mean([r["hit5"] for r in gold]),
        "mrr": _mean([r["rr"] for r in gold]),
        "ndcg_at_10": _mean([r["ndcg10"] for r in gold]),
        "context_recall": _mean([r["ctx_recall"] for r in gold]),
        "context_must_contain": _mean([r["contains"] for r in gold]),
        "false_weak_rate": _mean([float(r["weak"]) for r in gold]),
        "weak_recall_out_of_scope": _mean([float(r["weak"]) for r in oos]),
    }


def class_table(
    cases: Sequence[GoldCase], results: dict[str, dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    def cell(sub: list[GoldCase]) -> dict[str, Any]:
        n = len(sub)
        k = sum(int(results[c.id]["passed"]) for c in sub)
        lo, hi = wilson_interval(k, n)
        return {
            "n": n,
            "passed": k,
            "rate": round(k / n, _ROUND) if n else 0.0,
            "wilson95_low": lo,
            "wilson95_high": hi,
        }

    out: dict[str, dict[str, Any]] = {}
    for cls in CLASSES:
        sub = [c for c in cases if c.cls == cls]
        out[cls] = {**cell(sub), **{s: cell([c for c in sub if c.split == s]) for s in SPLITS}}
    return out


def hard_zero_counts(corpus: Corpus, cases: Sequence[GoldCase]) -> dict[str, int]:
    """Every golden question under every tenant, role (plus no labels) and three as_of dates.

    min_score is 0 (nothing is refused), the worst case for exposure. Each returned id is checked
    against the corpus truth; every count must be 0.
    """
    svc = make_service(corpus, 0.0)
    roles = {**corpus.roles, "none": frozenset()}
    tenants = sorted({r.tenant for r in corpus.recs})
    dates = (date(2025, 6, 1), corpus.as_of, date(2026, 12, 1))
    total = {"tenant_leak": 0, "acl_leak": 0, "stale_retrieval": 0}

    async def go() -> None:
        for q in sorted({c.question for c in cases}):
            for t in tenants:
                for labels in roles.values():
                    for d in dates:
                        res = await svc.retrieve(q, tenant_id=t, user_labels=labels, as_of=d)
                        ids = list(res.candidate_ids)
                        for p in res.passages:
                            ids.append(p.parent_id)
                            ids.extend(m.chunk_id for m in p.children)
                        for k, v in violations(t, labels, d, ids, corpus.recs).items():
                            total[k] += v

    with capture_logs():
        asyncio.run(go())
    return total


def read_min_score(root: Path, reranker_id: str | None = None) -> tuple[float, str]:
    """RERANK_MIN_SCORE chosen on the tune split, else 0.0 (the code default).

    The top-level value belongs to the lexical reranker; a model reranker keeps its own value
    under `by_reranker[<id>]` (its score scale differs) and falls back to the top-level one."""
    p = root / TUNING_FILE
    if not p.is_file():
        return 0.0, "default"
    data = _read_json(p)
    entry = data.get("by_reranker", {}).get(reranker_id) if reranker_id else None
    if entry is not None:
        v = float(entry["rerank_min_score"])
        if not -30.0 <= v <= 30.0:
            raise ValueError("rerank_min_score out of range")
        return v, f"{TUNING_FILE}#{reranker_id}"
    v = float(data["rerank_min_score"])
    if not 0.0 <= v <= 1.0:
        raise ValueError("rerank_min_score out of range")
    return v, TUNING_FILE


def _sha(paths: Sequence[Path]) -> str:
    h = hashlib.sha256()
    for p in paths:
        h.update(hashlib.sha256(p.read_bytes()).digest())
    return h.hexdigest()


def evaluate(root: Path = REPO_ROOT) -> dict[str, Any]:
    """Retrieval section of the report; gate-split numbers are the ones thresholds see."""
    gold_dir = golden_dir(root)
    corpus = load_corpus(gold_dir / "corpus.yaml")
    cases = load_cases(gold_dir / "smoke.yaml", corpus)
    min_score, source = read_min_score(root)
    results = run_cases(corpus, cases, min_score)
    gate, tune = select_split(cases, "gate"), select_split(cases, "tune")
    files = [gold_dir / "smoke.yaml", gold_dir / "corpus.yaml"]
    thr = thresholds_path(root)
    thr_key = "thresholds_sha256" if is_approved(root) else "thresholds_proposed_sha256"
    return {
        "golden_sha256": _sha(files),
        thr_key: _sha([thr]) if thr.is_file() else None,
        "n_cases": len(cases),
        "splits": {"tune": len(tune), "gate": len(gate)},
        "min_score": {"value": min_score, "source": source},
        "metrics": aggregate(gate, results),
        "tune_metrics": aggregate(tune, results),
        "classes": class_table(cases, results),
        "hard_zero": hard_zero_counts(corpus, cases),
        "cases": {c.id: bool(results[c.id]["passed"]) for c in cases},
    }
