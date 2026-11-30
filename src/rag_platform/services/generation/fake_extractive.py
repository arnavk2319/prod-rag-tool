"""Deterministic fallback answerer: no LLM, quotes the best passage with its citation.

The signature takes only the question and the packed context, so golden expectations cannot
reach it. Output is the verifier's JSON shape and passes the verifier by construction: the quote
is a verbatim slice of the cited parent and the claim text is that same slice.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from rag_platform.services.generation.verifier import MIN_QUOTE_CHARS, PackedUnit
from rag_platform.services.ingest.injection import find_injection

SERVED_MODEL = "fake-extractive"
SERVED_LABEL = "fallback answer, no LLM"
MIN_OVERLAP = 1
EXTRA_OVERLAP = 2  # a further passage adds a claim only on a stronger match (multi-part questions)
EXTRA_RATIO = 0.5  # ...and only if it scores at least this fraction of the best passage (R2-5)
MAX_CLAIMS = 3
_STOP = frozenset(
    [
        "what",
        "which",
        "when",
        "where",
        "does",
        "that",
        "this",
        "with",
        "from",
        "have",
        "who",
        "how",
        "the",
        "and",
        "for",
        "are",
        "was",
        "were",
    ]
)
_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


@dataclass(frozen=True)
class FakeAnswer:
    payload: str  # verifier JSON
    served_model: dict[str, str]


def _keywords(text: str) -> set[str]:
    words = (w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower()))
    return {w for w in words if len(w) > 2 and w not in _STOP}


def _best_sentence(question: str, text: str) -> tuple[str, int]:
    q = _keywords(question)
    best, score = "", 0
    for part in _SPLIT.split(text):
        sent = part.strip()
        s = len(q & _keywords(sent))
        if s > score and len(sent) >= MIN_QUOTE_CHARS and find_injection(sent) is None:
            best, score = sent, s
    return best, score


def answer(question: str, context: Sequence[PackedUnit]) -> FakeAnswer:
    """Quote the best-overlapping sentence of each strongly matching unit (best first, at most
    `MAX_CLAIMS`); abstain when no unit reaches the overlap floor. Sentences that look like
    injected instructions are never quoted (retrieved text is data)."""
    meta = {"id": SERVED_MODEL, "label": SERVED_LABEL}
    hits: list[tuple[str, int, PackedUnit]] = []
    for unit in context:
        sent, score = _best_sentence(question, unit.text)
        if score >= MIN_OVERLAP:
            hits.append((sent, score, unit))
    hits.sort(key=lambda h: -h[1])  # stable: ties keep unit order
    top = hits[0][1] if hits else 0
    keep = [
        h
        for i, h in enumerate(hits)
        if i == 0 or (h[1] >= EXTRA_OVERLAP and h[1] >= top * EXTRA_RATIO)
    ][:MAX_CLAIMS]
    if not keep:
        body = {"answer": "", "claims": [], "abstain": True}
    else:
        claims: list[dict[str, Any]] = [
            {"text": sent, "chunk_ids": [u.parent_id, *u.child_ids[:1]], "quote": sent}
            for sent, _, u in keep
        ]
        body = {
            "answer": " ".join(str(c["text"]) for c in claims),
            "claims": claims,
            "abstain": False,
        }
    return FakeAnswer(json.dumps(body, sort_keys=True), meta)
