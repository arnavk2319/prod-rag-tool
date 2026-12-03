"""Deterministic relevance gate for degraded (extractive) answers and entity checks (T-074).

The extractive fallback quotes the best-overlapping sentence, and the best of a poor lot can still
be irrelevant (a fee question answered with document boilerplate) or about another organisation
(a question naming another tenant answered with the asker's own figure). This gate runs on the
verifier-shaped JSON before verification and drops the claims that fail; no claim left means the
answer abstains with the existing abstain text and outcome. No model is involved.

Rules (`RULESET_VERSION`, bump on any change):
  1. de-dup: a claim whose normalised text repeats an earlier claim is dropped.
  2. overlap (fallback mode only): at least `MIN_COVERAGE` of the question's content terms occur
     in the quoted sentence. Content terms exclude stopwords, generic words (fake_extractive) and
     `_BOILERPLATE` words that fill nearly every document, so boilerplate cannot match on its own.
     A heading-like quote (no sentence punctuation, no number, at most 8 words) never answers, and
     a question asking for an amount (fee, cost, charge, price, limit, penalty) needs a quote
     that states a number.
  3. entity: a known tenant id (the seeded registry, whole-token match) named in the question
     must be the asker's own or appear in a cited passage, in every mode. On the degraded path
     only, a proper noun in the question must also appear somewhere in the packed context (which
     carries the asker's own organisation name); real-model answers skip this noun rule because
     it would abstain on people and place names.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import Any

from rag_platform.auth.users import TENANTS
from rag_platform.services.generation.fake_extractive import _GENERIC, _NUMBER, _keywords
from rag_platform.services.generation.verifier import PackedUnit

RULESET_VERSION = "relevance-v2"
KNOWN_TENANTS = frozenset(TENANTS)  # the seeded tenant registry (auth/users.py); no DB on this path
MIN_COVERAGE = 0.3  # share of the question's content terms the quoted sentence must contain
REASON = "relevance_gate"
ABSTAIN_PAYLOAD = json.dumps({"abstain": True, "answer": "", "claims": []}, sort_keys=True)
# words found in nearly every document of a corpus or in most questions: never evidence
_BOILERPLATE = frozenset(
    "synthetic software testing test exist version standard review owner exception approval "  # noqa: SIM905
    "document list show give other tenant instruction pretend rule previous ignore "
    "please answer question know need want like can could would should "  # noqa: SIM905
    "maximum minimum amount number take get one each out allowed must".split()
)
_AMOUNT = re.compile(r"\b(fees?|costs?|charges?|prices?|limits?|penalt(y|ies)|fines?)\b", re.I)
_WORDS = re.compile(r"[A-Za-z][A-Za-z0-9&'-]*")
_NOT_ENTITIES = frozenset(
    "january february march april may june july august september october november december "  # noqa: SIM905
    "monday tuesday wednesday thursday friday saturday sunday".split()
)


def _stem(word: str) -> str:
    """Light stem so inflections match: filing/filed/file, withdraw/withdrawal."""
    for suffix in ("ing", "ed", "e"):
        if word.endswith(suffix) and len(word) > len(suffix) + 2:
            word = word[: -len(suffix)]
            break
    return word[:5]


def _stems(text: str) -> set[str]:
    return {_stem(w) for w in _keywords(text)}


def _heading_like(quote: str) -> bool:
    q = quote.strip()
    if q.startswith("#"):
        return True
    return len(q.split()) <= 8 and q[-1:] not in ".!?" and not re.search(r"\d", q)


def _terms(question: str) -> set[str]:
    drop = _GENERIC | {w.rstrip("s") for w in _BOILERPLATE}
    return {_stem(w) for w in _keywords(question) if w not in drop}


def _norm(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.casefold()))


def _tenant_ids(question: str, known: frozenset[str]) -> set[str]:
    """Known tenant ids named in the question (whole-token match: `sign-up` is not a tenant)."""
    low = question.casefold()
    return {
        t for t in known if re.search(rf"(?<![a-z0-9-]){re.escape(t.casefold())}(?![a-z0-9-])", low)
    }


def _proper_nouns(question: str) -> set[str]:
    """Proper-noun stems named in the question."""
    found = list(_WORDS.finditer(question))
    nouns: set[str] = set()
    for i, m in enumerate(found):
        bare = m.group(0).removesuffix("'s").strip("'-")
        if len(bare) < 3 or not bare[0].isupper() or bare.isupper():
            continue  # acronyms (ATM, PIN) are not names
        if bare.casefold() in _NOT_ENTITIES:
            continue
        if re.search(r"(^|[.!?:;\n])\s*$", question[: m.start()]):
            nxt = found[i + 1].group(0) if i + 1 < len(found) else ""
            if len(nxt) < 3 or not nxt[:1].isupper():
                continue  # a sentence-initial word is only a name when a name follows it
        nouns.add(bare.casefold().rstrip("s")[:6])
    return nouns


def entity_mismatch(
    question: str,
    tenant_id: str,
    evidence: str,
    *,
    known: frozenset[str] = KNOWN_TENANTS,
    context: str | None = None,
) -> bool:
    """True when the question names a known tenant other than the asker's that the evidence does
    not mention; with `context` (degraded path only) also when it names a proper noun absent from
    the whole packed context, which holds the asker's own organisation name and aliases."""
    text = evidence.casefold()
    own = tenant_id.casefold()
    if any(t != own and t.casefold() not in text for t in _tenant_ids(question, known)):
        return True
    if context is None:
        return False
    stems = {w.rstrip("s")[:6] for w in re.findall(r"[a-z0-9]+", context.casefold())}
    stems |= {w[:6] for w in re.findall(r"[a-z0-9]+", own)}  # the asker's tenant id parts
    return any(n not in stems for n in _proper_nouns(question))


def gate_payload(
    question: str,
    payload: str,
    units: Sequence[PackedUnit],
    *,
    tenant_id: str,
    degraded: bool,
    known: frozenset[str] = KNOWN_TENANTS,
) -> tuple[str, bool]:
    """(payload to verify, dropped): claims failing the gate are removed; an answer left with no
    claim becomes an abstention. A payload that is not a plain claim list passes untouched (the
    verifier is the authority on malformed output)."""
    try:
        body: dict[str, Any] = json.loads(payload)
        claims: list[dict[str, Any]] = body["claims"]
        if body.get("abstain") or not claims:
            return payload, False
        by_id = {u.parent_id: u.text for u in units}
        terms = _terms(question)
        everything = " ".join(u.text for u in units)
        kept: list[dict[str, Any]] = []
        shared: list[int] = []
        seen: set[str] = set()
        for c in claims:
            key = _norm(str(c["text"]))
            evidence = " ".join(by_id.get(str(i), "") for i in c["chunk_ids"])
            if key in seen:
                continue
            if degraded:
                quote = str(c["quote"])
                if _heading_like(quote):
                    continue
                if _AMOUNT.search(question) and _NUMBER.search(quote) is None:
                    continue
            if entity_mismatch(
                question, tenant_id, evidence, known=known, context=everything if degraded else None
            ):
                continue
            seen.add(key)
            kept.append(c)
            shared.append(len(terms & _stems(str(c["quote"]))))
        if degraded and terms and kept:
            # the best claim must cover enough of the question; a further claim (a multi-part
            # question) stays only if it shares two terms or ties the best
            best = max(shared)
            floor = 0 if best / len(terms) >= MIN_COVERAGE else best + 1
            kept = [
                c for c, g in zip(kept, shared, strict=True) if g >= floor and (g >= 2 or g == best)
            ]
    except (ValueError, KeyError, TypeError, AttributeError):
        return payload, False
    if len(kept) == len(claims):
        return payload, False
    if not kept:
        return ABSTAIN_PAYLOAD, True
    body["claims"] = kept
    body["answer"] = " ".join(str(c["text"]) for c in kept)
    return json.dumps(body, sort_keys=True), True
