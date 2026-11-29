"""Audit detail guard: counts and ids only, never message or document content (T-027)."""

from typing import Any

from rag_platform.domain.errors import ValidationFailed

FORBIDDEN_KEYS = frozenset(
    {"message", "messages", "content", "text", "query", "question", "prompt", "answer", "body"}
)
MAX_VALUE_CHARS = 256


def safe_detail(detail: dict[str, Any]) -> dict[str, Any]:
    """Return `detail` if it carries no content-bearing key and no long string; else raise.

    Fail closed: a programming error that puts content into an audit row must surface in tests,
    not be written into an append-only table.
    """
    for key, value in detail.items():
        if key.lower() in FORBIDDEN_KEYS:
            raise ValidationFailed(f"audit detail key {key!r} is not allowed")
        if isinstance(value, str) and len(value) > MAX_VALUE_CHARS:
            raise ValidationFailed(f"audit detail value for {key!r} is too long")
        if isinstance(value, dict):
            safe_detail(value)
    return detail
