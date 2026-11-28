"""Mechanism-proof answer metrics: fake-extractive output run through the real verifier.

Not a model-quality number. Each visible chunk is packed as its own parent with one child id.
The answerer receives only the question and the packed context.
"""

from __future__ import annotations

from typing import Any

from rag_platform.services.generation import fake_extractive
from rag_platform.services.generation.verifier import (
    PackedUnit,
    VerifyResult,
    citation_validity,
    lexical_groundedness,
    verify,
)


def evaluate(cases: list[Any], visible: Any) -> dict[str, float]:
    results: list[VerifyResult] = []
    for case in cases:
        units = [PackedUnit(c.id, c.text, (f"{c.id}#0",)) for c in visible(case)]
        results.append(verify(fake_extractive.answer(case.question, units).payload, units))
    return {
        "lexical_groundedness": round(lexical_groundedness(results), 6),
        "citation_validity": round(citation_validity(results), 6),
    }
