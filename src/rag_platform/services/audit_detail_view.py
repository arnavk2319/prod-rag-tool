"""Read-time redaction of audit `detail` for the admin API (ADR-0012).

Never applied on write: the stored row and its hash chain are untouched. Detail is never logged.
"""

import json
import re
from typing import Any

from rag_platform.services.ingest.redaction import redact

ALLOWED_KEYS = frozenset(
    {
        "rebased_from",
        "policy_id",
        "version",
        "reason_code",
        "reason",
        "from",
        "to",
        "status",
        "change_kind",
        "count",
        "counts",
        "flag",
        "key",
        "value",
        "previous",
        "id",
        "document_id",
        "job_id",
        "passed",
        "gate",
        "outcome",
        "index_version",
        "parent",
        "kind",
    }  # fmt: skip
)
_SENSITIVE = re.compile(r"(?i)(secret|token|password|api[_-]?key|authorization|email|ssn)")
REDACTED = "[redacted]"
MAX_STR = 256
MAX_DEPTH = 2
MAX_BYTES = 2048


def _scalar(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value[:MAX_STR]).text[:MAX_STR]
    if value is None or isinstance(value, bool | int | float):
        return value
    return REDACTED


def _walk(value: Any, depth: int) -> Any:
    if isinstance(value, dict):
        if depth >= MAX_DEPTH:
            return REDACTED
        return _mapping(value, depth + 1)
    if isinstance(value, list):
        if depth >= MAX_DEPTH:
            return REDACTED
        return [_walk(v, depth + 1) for v in value]
    return _scalar(value)


def _mapping(detail: dict[str, Any], depth: int) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in detail.items():
        k = str(key)[:MAX_STR]
        if _SENSITIVE.search(k) or k not in ALLOWED_KEYS:
            out[k] = REDACTED
        else:
            out[k] = _walk(value, depth)
    return out


def redact_detail(detail: Any) -> dict[str, Any]:
    """Allow-list keys, mask PII in strings, cap string length, depth and total size."""
    if not isinstance(detail, dict):
        return {}
    out = _mapping(detail, 0)
    if len(json.dumps(out, default=str).encode()) <= MAX_BYTES:
        return out
    kept: dict[str, Any] = {"_truncated": True}
    for k, v in out.items():
        trial = {**kept, k: v}
        if len(json.dumps(trial, default=str).encode()) > MAX_BYTES:
            break
        kept = trial
    return kept
