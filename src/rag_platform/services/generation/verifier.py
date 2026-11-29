"""Code-only answer verifier (no model involved).

Input is the model's JSON ``{answer, claims[{text, chunk_ids, quote}], abstain}``. The packed
context unit is the parent passage (D-27): a claim cites the parent id plus the child chunk ids
inside it. A claim is verified only when
  1. every cited parent is in the packed context,
  2. every cited child id belongs to one of the cited parents,
  3. its quote is a near-substring (rapidfuzz partial ratio >= 90) of a cited parent's text,
  4. every number in the claim text appears in a cited parent's text.
The final text is assembled from verified claims only; the model's free-form ``answer`` is never
passed through. Retrieved text and model output are untrusted data: nothing here evaluates them.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from rapidfuzz import fuzz

from rag_platform.domain.ports import RetrievedPassage

QUOTE_MIN_RATIO = 90.0
MIN_QUOTE_CHARS = 8  # a 1-2 char quote is a partial match of almost anything
MAX_CLAIMS = 20
MAX_OUTPUT_CHARS = 20_000

Reason = Literal[
    "parent_not_in_context",
    "child_not_in_parent",
    "quote_not_found",
    "quote_too_short",
    "number_not_in_source",
    "no_citation",
]

_NUMBER = re.compile(r"\d[\d,]*(?:\.\d+)?")


@dataclass(frozen=True)
class PackedUnit:
    """One parent passage as packed into the prompt, with its matching child ids."""

    parent_id: str
    text: str
    child_ids: tuple[str, ...] = ()

    @classmethod
    def from_passage(cls, p: RetrievedPassage) -> PackedUnit:
        return cls(p.parent_id, p.text, tuple(c.chunk_id for c in p.children))


class Claim(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1, max_length=2000)
    chunk_ids: list[str] = Field(max_length=16)
    quote: str = Field(max_length=2000)


class AnswerPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    answer: str = Field(default="", max_length=MAX_OUTPUT_CHARS)
    claims: list[Claim] = Field(default_factory=list, max_length=MAX_CLAIMS)
    abstain: bool = False


@dataclass(frozen=True)
class Rejection:
    index: int
    reason: Reason


@dataclass(frozen=True)
class VerifiedClaim:
    text: str
    parent_ids: tuple[str, ...]
    child_ids: tuple[str, ...]
    quote: str


@dataclass(frozen=True)
class VerifyResult:
    status: Literal["verified", "abstained", "failed", "schema_invalid"]
    text: str  # assembled from verified claims only
    claims: tuple[VerifiedClaim, ...] = ()
    rejections: tuple[Rejection, ...] = ()
    errors: tuple[str, ...] = field(default=())

    @property
    def ok(self) -> bool:
        """True when the answer may be shown: verified claims only, or an explicit abstain."""
        return self.status in ("verified", "abstained")


def collapse_ws(text: str) -> tuple[str, list[int]]:
    """Collapse whitespace runs to one space; `offsets[i]` is the original index of char i."""
    chars: list[str] = []
    offsets: list[int] = []
    prev_space = False
    for i, ch in enumerate(text):
        if ch.isspace():
            if not prev_space:
                chars.append(" ")
                offsets.append(i)
            prev_space = True
        else:
            chars.append(ch)
            offsets.append(i)
            prev_space = False
    return "".join(chars), offsets


def numbers_in(text: str) -> set[str]:
    return {m.group(0).rstrip(",").replace(",", "") for m in _NUMBER.finditer(text)}


def _check_claim(claim: Claim, units: Mapping[str, PackedUnit]) -> Reason | None:
    if not claim.chunk_ids:
        return "no_citation"
    child_owner: dict[str, set[str]] = {}
    for u in units.values():
        for cid in u.child_ids:
            child_owner.setdefault(cid, set()).add(u.parent_id)
    parents: list[str] = []
    children: list[str] = []
    for cid in claim.chunk_ids:
        if cid in units:
            parents.append(cid)
        elif cid in child_owner:
            children.append(cid)
        else:
            return "parent_not_in_context"
    if not parents:
        return "parent_not_in_context"
    for cid in children:
        if not child_owner[cid] & set(parents):
            return "child_not_in_parent"
    quote = collapse_ws(claim.quote.strip())[0]
    if len(quote) < MIN_QUOTE_CHARS:
        return "quote_too_short"
    if not any(
        fuzz.partial_ratio(quote, collapse_ws(units[p].text)[0]) >= QUOTE_MIN_RATIO for p in parents
    ):
        return "quote_not_found"
    source_numbers: set[str] = set()
    for p in parents:
        source_numbers |= numbers_in(units[p].text)
    if not numbers_in(claim.text) <= source_numbers:
        return "number_not_in_source"
    return None


def parse_payload(raw: str | Mapping[str, Any]) -> AnswerPayload:
    """Validate model output; raises ValueError (never anything else) on bad input."""
    try:
        if isinstance(raw, str):
            if len(raw) > MAX_OUTPUT_CHARS * 2:
                raise ValueError("output too large")
            data = json.loads(raw)
        else:
            data = dict(raw)
        return AnswerPayload.model_validate(data)
    except (json.JSONDecodeError, ValidationError, TypeError, ValueError, RecursionError) as e:
        raise ValueError(type(e).__name__) from e


def verify(raw: str | Mapping[str, Any], context: Iterable[PackedUnit]) -> VerifyResult:
    """Verify model output against the packed context. Abstain wins over any claims."""
    try:
        payload = parse_payload(raw)
    except ValueError as e:
        return VerifyResult("schema_invalid", "", errors=(str(e),))
    if payload.abstain:
        return VerifyResult("abstained", "")
    units = {u.parent_id: u for u in context}
    good: list[VerifiedClaim] = []
    bad: list[Rejection] = []
    for i, claim in enumerate(payload.claims):
        reason = _check_claim(claim, units)
        if reason is not None:
            bad.append(Rejection(i, reason))
            continue
        ids = claim.chunk_ids
        good.append(
            VerifiedClaim(
                claim.text.strip(),
                tuple(c for c in ids if c in units),
                tuple(c for c in ids if c not in units),
                claim.quote.strip(),
            )
        )
    text = " ".join(c.text for c in good)
    status: Literal["verified", "failed"] = "verified" if good and not bad else "failed"
    return VerifyResult(status, text, tuple(good), tuple(bad))


def lexical_groundedness(results: Sequence[VerifyResult]) -> float:
    """Share of non-abstaining answers that fully verify (the eval metric)."""
    answered = [r for r in results if r.status != "abstained"]
    return sum(r.status == "verified" for r in answered) / len(answered) if answered else 1.0


def citation_validity(results: Sequence[VerifyResult]) -> float:
    """Share of submitted claims that verified."""
    good = sum(len(r.claims) for r in results)
    total = good + sum(len(r.rejections) for r in results)
    return good / total if total else 1.0
