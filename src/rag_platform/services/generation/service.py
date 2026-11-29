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

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Literal, Protocol

import structlog
from rapidfuzz import fuzz

from rag_platform.domain.policy import PolicyRepository
from rag_platform.generation_settings import GenerationSettings, get_generation_settings
from rag_platform.guardrail_settings import GuardrailSettings, get_guardrail_settings
from rag_platform.llm.provider import Message
from rag_platform.llm.schemas import GenerationOutput
from rag_platform.llm.wrapper import Attempt, LLMClient
from rag_platform.metrics import GENERATION_OUTCOME, LLM_FALLBACK, LLM_REQUESTS
from rag_platform.services.generation import fake_extractive
from rag_platform.services.generation.guardrails import check_input, filter_output, scan_context
from rag_platform.services.generation.prompts import (
    PromptProfile,
    PromptTemplate,
    load_profile,
    load_prompt,
    render_answer_prompt,
)
from rag_platform.services.generation.rewrite import Turn, rewrite_query
from rag_platform.services.generation.verifier import (
    QUOTE_MIN_RATIO,
    PackedUnit,
    VerifiedClaim,
    collapse_ws,
    verify,
)
from rag_platform.services.retrieval.service import RetrievalResult, Source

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
    reason: str | None = None  # weak_evidence | model_abstained | chain_exhausted | guard reason
    banner: str | None = None
    evidence: list[EvidencePassage] = field(default_factory=list)
    cacheable: bool = True  # evidence-only and degraded results are never cached
    filtered: dict[str, int] = field(default_factory=dict)  # output-filter counts, no text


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
    ) -> None:
        self._retriever = retriever
        self._client = client
        self._policies = policies
        self._settings = settings
        self._guard = guard_settings
        self._template = template or load_prompt("rag-answer")
        llms = [m for m in client.chain.enabled_models() if m.kind == "ollama"]
        self._profile = profile or load_profile(llms[0].name if llms else "default")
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
        return p.policy_hash, f"{p.embedder_id}@{p.embedder_version}"

    def _done(self, resp: GenerationResponse, **fields: object) -> GenerationResponse:
        GENERATION_OUTCOME.labels(outcome=resp.outcome, mode=resp.mode).inc()
        for i, a in enumerate(resp.attempts):
            LLM_REQUESTS.labels(model=a.model, outcome=a.outcome).inc()
            if i and resp.attempts[i - 1].outcome != "ok":
                before = resp.attempts[i - 1]
                LLM_FALLBACK.labels(
                    from_model=before.model, to_model=a.model, reason=before.outcome
                ).inc()
        log.info(
            "generation",
            outcome=resp.outcome,
            mode=resp.mode,
            reason=resp.reason,
            served_model=resp.versions.served_model,
            attempts=[(a.model, a.outcome) for a in resp.attempts],
            citations=len(resp.citations),
            **fields,
        )
        return resp

    async def answer(
        self,
        question: str,
        *,
        tenant_id: str,
        user_labels: frozenset[str],
        history: Sequence[Turn] = (),
        as_of: date | None = None,
        retrieval_only: bool | None = None,
    ) -> GenerationResponse:
        gs = self._settings or get_generation_settings()
        evidence_only = (
            not gs.generation_enabled
            or gs.retrieval_only
            or (retrieval_only if retrieval_only is not None else False)
        )
        none = (None, None)
        verdict = check_input(question, settings=self._guard or get_guardrail_settings())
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
            query = await rewrite_query(
                self._client, question, history, self._profile, settings=self._guard
            )
        res = await self._retriever.retrieve(
            query, tenant_id=tenant_id, user_labels=user_labels, as_of=as_of
        )
        policy = await self._policy(res.index_version)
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
        return self._done(await self._generate(question, res, policy))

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
        self, question: str, res: RetrievalResult, policy: tuple[str | None, str | None]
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
        versions = self._versions(served, res, policy)
        if payload is None:
            return GenerationResponse(
                "abstained", "none", ABSTAIN_TEXT, [], self._versions(None, res, policy),
                attempts, reason="chain_exhausted", cacheable=False,
            )  # fmt: skip
        vr = verify(payload, units)  # the only source of the final text
        if vr.status != "verified":
            return GenerationResponse(
                "abstained", mode, ABSTAIN_TEXT, [], versions, attempts,
                reason="model_abstained", cacheable=mode == "generated",
            )  # fmt: skip
        filtered = filter_output(vr.text, settings=self._guard)
        return GenerationResponse(
            "answered", mode, filtered.text, build_citations(vr.claims, units, res.sources),
            versions, attempts, cacheable=mode == "generated", filtered=filtered.counts,
        )  # fmt: skip
