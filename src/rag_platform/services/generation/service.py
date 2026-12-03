"""Generation service: guard -> rewrite -> retrieve -> abstain or answer -> filter.

Order per request:
  1. input guard (rejects before anything else runs);
  2. optional follow-up rewrite (skipped in evidence-only mode: it needs a model);
  3. retrieval under tenant/ACL/date filters (the existing service);
  4. weak evidence -> abstain, no model call;
  5. evidence-only (`generation_enabled=false` or retrieval-only): top passages + banner;
  6. prompt render -> LLM chain through the one wrapper, each output checked by the code verifier;
  7. chain exhausted -> `fake-extractive` (verified by construction);
  8. output filter on the final text.
The answer text is only ever assembled from verified claims. Retrieved text, questions and
answers are never logged: only ids, counts, outcomes and model names.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from typing import Any, Literal, Protocol

import structlog
from rapidfuzz import fuzz

from rag_platform.domain.errors import EmbedderMismatch
from rag_platform.domain.policy import PolicyRepository
from rag_platform.generation_settings import GenerationSettings, get_generation_settings
from rag_platform.guardrail_settings import GuardrailSettings, get_guardrail_settings
from rag_platform.llm.provider import Message
from rag_platform.llm.schemas import GenerationOutput
from rag_platform.llm.wrapper import Attempt, LLMClient
from rag_platform.metrics import (
    GENERATION_OUTCOME,
    LLM_FALLBACK,
    LLM_LATENCY,
    LLM_REQUESTS,
    LLM_TOKENS,
    TRACE_WRITE_FAILED,
)
from rag_platform.services.generation import fake_extractive, relevance
from rag_platform.services.generation.guardrails import check_input, filter_output, scan_context
from rag_platform.services.generation.prompts import (
    PromptProfile,
    PromptTemplate,
    load_profile,
    load_prompt,
    render_answer_prompt,
)
from rag_platform.services.generation.rewrite import Turn, rewrite_query
from rag_platform.services.generation.trace import (
    TraceConflict,
    TraceRecord,
    TraceWriter,
    attempt_dict,
    clean_trace_id,
    fallbacks,
)
from rag_platform.services.generation.verifier import (
    QUOTE_MIN_RATIO,
    PackedUnit,
    VerifiedClaim,
    collapse_ws,
    verify,
)
from rag_platform.services.registry import PointerCache
from rag_platform.services.retrieval.service import RetrievalResult, Source
from rag_platform.trace_settings import TraceSettings, get_trace_settings

log = structlog.get_logger("generation")

EVIDENCE_TOP_N = 3
ABSTAIN_TEXT = "I don't know: there is no supporting context for this question in your documents."
BANNER = "Showing the most relevant passages only. No answer was generated."
REJECT_TEXT = "This question cannot be processed."
Outcome = Literal["answered", "abstained", "evidence_only", "rejected"]
Mode = Literal["generated", "fallback", "evidence_only", "none"]


class Retriever(Protocol):
    async def retrieve(
        self, query: str, *, tenant_id: str, user_labels: frozenset[str], as_of: date | None = None
    ) -> RetrievalResult: ...


@dataclass(frozen=True)
class Citation:
    document_id: str
    parent_id: str
    chunk_ids: tuple[str, ...]
    span: tuple[int, int]  # offsets of the quote inside the parent text (D-27)


@dataclass(frozen=True)
class EvidencePassage:
    document_id: str
    parent_id: str
    chunk_ids: tuple[str, ...]
    span: tuple[int, int]  # the whole parent text
    text: str


@dataclass(frozen=True)
class Versions:
    served_model: str | None  # None: abstain, rejected or evidence-only (no model answered)
    prompt: str
    policy_hash: str | None
    index_version: str | None
    embedding_model: str | None
    chain: str


@dataclass
class GenerationResponse:
    outcome: Outcome
    mode: Mode
    answer: str
    citations: list[Citation]
    versions: Versions
    attempts: list[Attempt] = field(default_factory=list)
    # reason: weak_evidence | model_abstained | relevance_gate | chain_exhausted
    # | budget_exhausted | guard reason
    reason: str | None = None
    banner: str | None = None
    evidence: list[EvidencePassage] = field(default_factory=list)
    cacheable: bool = True  # evidence-only and degraded results are never cached
    filtered: dict[str, int] = field(default_factory=dict)  # output-filter counts, no text


@dataclass
class _Ctx:
    """What one request observed, for its trace: stage timings and the retrieval result."""

    stages: dict[str, int] = field(default_factory=dict)
    res: RetrievalResult | None = None
    registry_prompt: str | None = None  # champion pointer from Postgres (ADR-0009)


def _ms(t0: float) -> int:
    return int((time.perf_counter() - t0) * 1000)


def locate(quote: str, text: str) -> tuple[int, int] | None:
    """Offsets of `quote` in the ORIGINAL `text`; whitespace is collapsed on both sides for the
    match (exact when possible, else the best fuzzy alignment) and mapped back."""
    q, _ = collapse_ws(quote.strip())
    t, offsets = collapse_ws(text)
    if not q:
        return (0, 0)
    i = t.find(q)
    if i >= 0:
        start, end = i, i + len(q)
    else:
        al = fuzz.partial_ratio_alignment(q, t)
        if al is None or al.score < QUOTE_MIN_RATIO or al.dest_end <= al.dest_start:
            return None
        start, end = al.dest_start, al.dest_end
    if end > len(offsets) or start >= len(offsets):
        return None
    return (offsets[start], offsets[end - 1] + 1)


def build_citations(
    claims: Sequence[VerifiedClaim], units: Sequence[PackedUnit], sources: dict[str, Source]
) -> list[Citation]:
    by_id = {u.parent_id: u for u in units}
    out: list[Citation] = []
    for claim in claims:
        for pid in claim.parent_ids:
            unit = by_id[pid]
            span = locate(claim.quote, unit.text)
            if span is None:
                continue
            own = tuple(c for c in claim.child_ids if c in unit.child_ids) or unit.child_ids
            src = sources.get(pid)
            cit = Citation(src.doc_id if src else "", pid, own, span)
            if cit not in out:
                out.append(cit)
            break  # one citation per claim: the first parent that holds the quote
    return out


class GenerationService:
    def __init__(
        self,
        retriever: Retriever,
        client: LLMClient,
        *,
        policies: PolicyRepository | None = None,
        settings: GenerationSettings | None = None,
        guard_settings: GuardrailSettings | None = None,
        template: PromptTemplate | None = None,
        profile: PromptProfile | None = None,
        traces: TraceWriter | None = None,
        trace_settings: TraceSettings | None = None,
        pointers: PointerCache | None = None,
    ) -> None:
        self._pointers = pointers
        self._trace_settings = trace_settings
        self._traces = traces
        self._retriever = retriever
        self._client = client
        self._policies = policies
        self._settings = settings
        self._guard = guard_settings
        self._template = template or load_prompt("rag-answer")
        llms = [m for m in client.chain.enabled_models() if m.kind == "ollama"]
        self._profile = profile or load_profile(llms[0].name if llms else "default")
        self._model_free = not llms  # no real model: the extractive answer is the design
        self._fake_enabled = any(m.kind == "fake-extractive" for m in client.chain.enabled_models())

    def _versions(
        self, served: str | None, res: RetrievalResult | None, policy: tuple[str | None, str | None]
    ) -> Versions:
        return Versions(
            served_model=served,
            prompt=self._template.reported_version,
            policy_hash=policy[0],
            index_version=res.index_version if res else None,
            embedding_model=policy[1],
            chain=self._client.chain.version,
        )

    def cache_versions(self) -> tuple[str, str]:
        """(prompt version, chain version): parts of the answer-cache key."""
        return self._template.reported_version, self._client.chain.version

    async def trace_cache_hit(
        self,
        *,
        trace_id: str | None,
        message_id: str,
        tenant_id: str,
        outcome: str,
        versions: dict[str, Any],
        served_model: str | None,
        latency_ms: int,
    ) -> None:
        """The trace row of a request answered from the cache: no retrieval, no model call."""
        tid = clean_trace_id(
            trace_id or str(structlog.contextvars.get_contextvars().get("trace_id") or "")
        )
        await self._write_trace(
            TraceRecord(
                trace_id=tid,
                message_id=message_id,
                tenant_id=tenant_id,
                outcome=outcome,
                cache="hit",
                versions=versions,
                llm={
                    "served_model": served_model or "none",
                    "attempts": [],
                    "fallbacks": [],
                    "mode": "none",
                    "reason": "cache_hit",
                },
                tokens={"in": 0, "out": 0, "usd": 0.0},
                latency_ms={"total": latency_ms},
            )
        )

    async def _policy(self, index_version: str | None) -> tuple[str | None, str | None]:
        """(policy_hash, embedding model) of the served index version; None when unknown."""
        if self._policies is None or index_version is None:
            return None, None
        try:
            p = await self._policies.get_for_version(index_version)
        except Exception as e:  # noqa: BLE001 - version info must not fail an answer
            log.warning("policy_lookup_failed", error=type(e).__name__)
            return None, None
        if p is None:
            return None, None
        ref = getattr(self._retriever, "embedder_ref", None)
        if ref is not None and (p.embedder_id, p.embedder_version) != ref:
            # never search a different vector space: refuse (the result is discarded)
            log.error("embedder_mismatch", index_version=index_version)
            raise EmbedderMismatch
        return p.policy_hash, f"{p.embedder_id}@{p.embedder_version}"

    def _done(self, resp: GenerationResponse) -> GenerationResponse:
        GENERATION_OUTCOME.labels(outcome=resp.outcome, mode=resp.mode).inc()
        for i, a in enumerate(resp.attempts):
            LLM_REQUESTS.labels(model=a.model, outcome=a.outcome).inc()
            LLM_LATENCY.labels(model=a.model).observe(a.latency_ms / 1000)
            LLM_TOKENS.labels(model=a.model, dir="in").inc(a.tokens_in)
            LLM_TOKENS.labels(model=a.model, dir="out").inc(a.tokens_out)
            if i and resp.attempts[i - 1].outcome != "ok":
                before = resp.attempts[i - 1]
                LLM_FALLBACK.labels(before.model, a.model, before.outcome).inc()
        return resp

    def _record(
        self,
        trace_id: str,
        message_id: str | None,
        tenant_id: str,
        resp: GenerationResponse | None,
        ctx: _Ctx,
        total_ms: int,
    ) -> TraceRecord:
        res = ctx.res
        retrieval: dict[str, object] = {}
        if res is not None:
            cap = (self._trace_settings or get_trace_settings()).trace_max_chunks
            chunks: list[dict[str, Any]] = sorted(
                (
                    {"id": c.chunk_id, "parent_id": p.parent_id, "score": round(c.score, 6)}
                    for p in res.passages
                    for c in p.children
                ),
                key=lambda x: -x["score"],
            )
            retrieval = {
                "status": res.status,
                "top_score": res.top_score,
                "candidates": len(res.candidate_ids),
                "chunks_total": len(chunks),
                "chunks": chunks[:cap],
            }
        attempts = resp.attempts if resp else []
        v = resp.versions if resp else None
        return TraceRecord(
            trace_id=trace_id,
            message_id=message_id,
            tenant_id=tenant_id,
            outcome=resp.outcome if resp else "error",
            cache="bypass",
            versions={
                "index": v.index_version if v else (res.index_version if res else None),
                "prompt": v.prompt if v else self._template.reported_version,
                "registry_prompt": ctx.registry_prompt,
                "chain": v.chain if v else self._client.chain.version,
                "embedding_model": v.embedding_model if v else None,
                "policy_hash": v.policy_hash if v else None,
            },
            retrieval=retrieval,
            llm={
                "served_model": (v.served_model if v else None) or "none",
                "attempts": [attempt_dict(a) for a in attempts],
                "fallbacks": fallbacks(attempts),
                "mode": resp.mode if resp else "none",
                "reason": resp.reason if resp else None,
            },
            tokens={
                "in": sum(a.tokens_in for a in attempts),
                "out": sum(a.tokens_out for a in attempts),
                "usd": round(sum(a.usd for a in attempts), 6),
            },
            latency_ms={**ctx.stages, "total": total_ms},
        )

    async def _write_trace(self, rec: TraceRecord) -> None:
        """One row per request; a failed write is logged and counted, never raised."""
        if self._traces is None:
            return
        timeout = (self._trace_settings or get_trace_settings()).trace_write_timeout_s
        try:
            await asyncio.wait_for(self._traces.write(rec), timeout)
        except Exception as e:  # noqa: BLE001 - tracing must not fail the request
            reason = (
                "timeout"
                if isinstance(e, TimeoutError)
                else "conflict"
                if isinstance(e, TraceConflict)
                else type(e).__name__
            )
            TRACE_WRITE_FAILED.labels(reason=reason).inc()
            log.error(
                "trace_write_failed", trace_id=rec.trace_id, error=type(e).__name__, reason=reason
            )

    async def answer(
        self,
        question: str,
        *,
        tenant_id: str,
        user_labels: frozenset[str],
        history: Sequence[Turn] = (),
        as_of: date | None = None,
        retrieval_only: bool | None = None,
        trace_id: str | None = None,
        message_id: str | None = None,
        cache_status: str = "bypass",
    ) -> GenerationResponse:
        """Run one request and write its trace (row + one log line) whatever the outcome."""
        tid = clean_trace_id(
            trace_id or str(structlog.contextvars.get_contextvars().get("trace_id") or "")
        )
        ctx, t0 = _Ctx(), time.perf_counter()
        if self._pointers is not None:
            ctx.registry_prompt = await self._pointers.get(self._template.name)  # never raises
        try:
            resp = await self._run(
                question, tenant_id, user_labels, history, as_of, retrieval_only, ctx
            )
        except Exception as e:
            rec = replace(
                self._record(tid, message_id, tenant_id, None, ctx, _ms(t0)), cache=cache_status
            )
            log.error("generation", trace_id=tid, outcome="error", error=type(e).__name__)
            await self._write_trace(rec)
            raise
        rec = replace(
            self._record(tid, message_id, tenant_id, resp, ctx, _ms(t0)), cache=cache_status
        )
        log.info(
            "generation",
            trace_id=tid,
            outcome=resp.outcome,
            mode=resp.mode,
            reason=resp.reason,
            served_model=rec.llm["served_model"],
            attempts=[(a.model, a.outcome) for a in resp.attempts],
            citations=len(resp.citations),
            latency_ms=rec.latency_ms,
        )
        await self._write_trace(rec)
        return resp

    async def _run(
        self,
        question: str,
        tenant_id: str,
        user_labels: frozenset[str],
        history: Sequence[Turn],
        as_of: date | None,
        retrieval_only: bool | None,
        ctx: _Ctx,
    ) -> GenerationResponse:
        gs = self._settings or get_generation_settings()
        evidence_only = (
            not gs.generation_enabled
            or gs.retrieval_only
            or (retrieval_only if retrieval_only is not None else False)
        )
        none = (None, None)
        t = time.perf_counter()
        verdict = check_input(question, settings=self._guard or get_guardrail_settings())
        ctx.stages["guard"] = _ms(t)
        if not verdict.ok:
            return self._done(
                GenerationResponse(
                    "rejected",
                    "none",
                    REJECT_TEXT,
                    [],
                    self._versions(None, None, none),
                    reason=verdict.reason,
                    cacheable=False,
                )  # fmt: skip
            )
        query = question
        if history and not evidence_only:
            t = time.perf_counter()
            query = await rewrite_query(
                self._client, question, history, self._profile, settings=self._guard
            )
            ctx.stages["rewrite"] = _ms(t)
        t = time.perf_counter()
        res = await self._retriever.retrieve(
            query, tenant_id=tenant_id, user_labels=user_labels, as_of=as_of
        )
        ctx.stages["retrieve"] = _ms(t)
        ctx.res = res
        try:
            policy = await self._policy(res.index_version)
        except EmbedderMismatch:
            ctx.res = None  # wrong-space ids and scores must not reach the error trace row
            raise
        if res.weak:
            return self._done(
                GenerationResponse(
                    "abstained",
                    "none",
                    ABSTAIN_TEXT,
                    [],
                    self._versions(None, res, policy),
                    reason="weak_evidence",
                )  # fmt: skip
            )
        scan_context(p.text for p in res.passages)
        if evidence_only:
            return self._done(self._evidence_only(res, policy))
        t = time.perf_counter()
        resp = await self._generate(question, res, policy, tenant_id)
        ctx.stages["generate"] = _ms(t)
        return self._done(resp)

    def _evidence_only(
        self, res: RetrievalResult, policy: tuple[str | None, str | None]
    ) -> GenerationResponse:
        counts: dict[str, int] = {}
        passages: list[EvidencePassage] = []
        for p in res.passages[:EVIDENCE_TOP_N]:
            f = filter_output(p.text, settings=self._guard)
            for k, v in f.counts.items():
                counts[k] = counts.get(k, 0) + v
            src = res.sources.get(p.parent_id)
            passages.append(
                EvidencePassage(
                    src.doc_id if src else p.doc_id,
                    p.parent_id,
                    tuple(c.chunk_id for c in p.children),
                    (0, len(p.text)),
                    f.text,
                )
            )
        return GenerationResponse(
            "evidence_only", "evidence_only", "", [], self._versions(None, res, policy),
            banner=BANNER, evidence=passages, cacheable=False, filtered=counts,
        )  # fmt: skip

    async def _generate(
        self,
        question: str,
        res: RetrievalResult,
        policy: tuple[str | None, str | None],
        tenant_id: str = "",
    ) -> GenerationResponse:
        units = [PackedUnit.from_passage(p) for p in res.passages]
        messages: list[Message] = render_answer_prompt(
            question, units, self._profile, self._template
        )

        def verified(out: GenerationOutput) -> bool:
            return verify(out.model_dump_json(), units).ok

        attempts: list[Attempt] = []
        served: str | None = None
        payload: str | None = None
        try:
            result = await self._client.generate(messages, verify=verified)
        except Exception as e:  # noqa: BLE001 - degrade to the fallback tier, never fail the request
            log.error("llm_chain_error", error=type(e).__name__)
            attempts.append(Attempt(model="chain", outcome="error"))  # keep the failure visible
        else:
            attempts = list(result.attempts)
            if result.output is not None:
                served, payload = result.served_model, result.output.model_dump_json()
        mode: Mode = "generated"
        if payload is None and self._fake_enabled:
            fa = fake_extractive.answer(question, units)
            served, payload, mode = fake_extractive.SERVED_MODEL, fa.payload, "fallback"
            attempts.append(Attempt(model=served, outcome="ok"))
        gated = False
        if payload is not None:
            # overlap check only on a degraded fallback; a model-free chain's extractive answer
            # is the design and is tuned by the eval, so it gets the entity check alone
            degraded = mode == "fallback" and not self._model_free
            payload, gated = relevance.gate_payload(
                question, payload, units, tenant_id=tenant_id, degraded=degraded
            )
        versions = self._versions(served, res, policy)
        over_budget = any(a.outcome == "budget_exhausted" for a in attempts)
        if payload is None:
            return GenerationResponse(
                "abstained", "none", ABSTAIN_TEXT, [], self._versions(None, res, policy),
                attempts, reason="budget_exhausted" if over_budget else "chain_exhausted",
                cacheable=False,
            )  # fmt: skip
        # a fallback after a failed model chain is degraded and never cached; with no model
        # configured at all the extractive answer is deterministic and cached like any other
        cacheable = mode == "generated" or (mode == "fallback" and self._model_free)
        vr = verify(payload, units)  # the only source of the final text
        if vr.status != "verified":
            return GenerationResponse(
                "abstained", mode, ABSTAIN_TEXT, [], versions, attempts,
                reason=relevance.REASON if gated else "model_abstained", cacheable=cacheable,
            )  # fmt: skip
        filtered = filter_output(vr.text, settings=self._guard)
        return GenerationResponse(
            "answered", mode, filtered.text, build_citations(vr.claims, units, res.sources),
            versions, attempts, reason="budget_exhausted" if over_budget else None,
            cacheable=cacheable, filtered=filtered.counts,
        )  # fmt: skip
