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

from rag_platform.services.generation.verifier import MIN_QUOTE_CHARS, PackedUnit

SERVED_MODEL = "fake-extractive"
SERVED_LABEL = "fallback answer, no LLM"
MIN_OVERLAP = 1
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
        if s > score and len(sent) >= MIN_QUOTE_CHARS:
            best, score = sent, s
    return best, score


def answer(question: str, context: Sequence[PackedUnit]) -> FakeAnswer:
    """Quote the best-overlapping sentence (ties: earlier unit); abstain below the overlap floor."""
    meta = {"id": SERVED_MODEL, "label": SERVED_LABEL}
    best: tuple[str, int, PackedUnit] | None = None
    for unit in context:
        sent, score = _best_sentence(question, unit.text)
        if score >= MIN_OVERLAP and (best is None or score > best[1]):
            best = (sent, score, unit)
    if best is None:
        body = {"answer": "", "claims": [], "abstain": True}
    else:
        sent, _, unit = best
        ids = [unit.parent_id, *unit.child_ids[:1]]  # parent + best-matching child
        body = {
            "answer": sent,
            "claims": [{"text": sent, "chunk_ids": ids, "quote": sent}],
            "abstain": False,
        }
    return FakeAnswer(json.dumps(body, sort_keys=True), meta)
