"""Redact-before-store for chat messages (ADR-0013). Reuses the ingest classifier as is.

Generation, rewrite and retrieval see the original text in memory; only what is written to
`chat_messages` (and the answer-cache key) goes through here. Text with no PII is stored
unchanged; text with PII is stored in its normalised form with typed placeholders.
"""

from rag_platform.services.ingest.reasons import IngestError
from rag_platform.services.ingest.redaction import normalise, redact

TOO_LONG = "[REDACTED: message too long to classify]"


def redact_counts(text: str) -> tuple[str, dict[str, int]]:
    """(text to store, counts by placeholder). Fails closed: an unclassifiable text is dropped."""
    try:
        res = redact(text)
    except IngestError:
        return TOO_LONG, {"[OVERSIZE]": 1}
    if res.total == 0:
        return text, {}
    return res.text, dict(res.counts)


def redact_for_store(text: str) -> str:
    return redact_counts(text)[0]


def redacted_normalised(text: str) -> str:
    """Stable text for cache keys: placeholders in, normalisation applied, never the raw PII."""
    return normalise(redact_for_store(text))
