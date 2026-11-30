"""request_traces row -> TraceSummary / TraceDetail.

The row holds ids, numbers and enums only (ADR-0003), so nothing here can carry a question or an
answer. Retrieved chunks are listed only when the caller may read them (`chunk_docs`).
"""

import base64
import binascii
from datetime import datetime
from typing import Any

from rag_platform.api.schemas import (
    Attempt,
    CacheStatus,
    RetrievedChunk,
    StageLatency,
    TraceDetail,
    TraceSummary,
)
from rag_platform.domain.errors import ValidationFailed


def _num(v: Any) -> int:
    return int(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0


def _dict(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _served(row: dict[str, Any]) -> str | None:
    served = _dict(row.get("llm")).get("served_model")
    return served if isinstance(served, str) and served != "none" else None


def _cache(row: dict[str, Any]) -> CacheStatus:
    c = row.get("cache")
    return CacheStatus(c) if c in {x.value for x in CacheStatus} else CacheStatus.bypass


def trace_summary(row: dict[str, Any]) -> TraceSummary:
    return TraceSummary(
        trace_id=row["trace_id"],
        message_id=row.get("message_id"),
        at=row["at"],
        outcome=row["outcome"],
        served_model=_served(row),
        cache=_cache(row),
        latency_ms=_num(_dict(row.get("latency_ms")).get("total")),
    )


def retrieved_ids(row: dict[str, Any]) -> list[str]:
    chunks = _dict(row.get("retrieval")).get("chunks")
    return [str(c["id"]) for c in chunks if isinstance(c, dict) and "id" in c] if chunks else []


def index_version(row: dict[str, Any]) -> str | None:
    v = _dict(row.get("versions")).get("index")
    return v if isinstance(v, str) else None


def trace_detail(row: dict[str, Any], chunk_docs: dict[str, str] | None = None) -> TraceDetail:
    latency = _dict(row.get("latency_ms"))
    llm = _dict(row.get("llm"))
    docs = chunk_docs or {}
    chunks = _dict(row.get("retrieval")).get("chunks")
    prompt = _dict(row.get("versions")).get("prompt")
    tokens = _dict(row.get("tokens"))
    usd = tokens.get("usd")
    return TraceDetail(
        **trace_summary(row).model_dump(),
        attempts=[
            Attempt(
                model=str(a.get("model", "")),
                outcome=str(a.get("outcome", "")),
                latency_ms=_num(a.get("latency_ms")),
                tokens_in=_num(a.get("tokens_in")),
                tokens_out=_num(a.get("tokens_out")),
            )
            for a in llm.get("attempts") or []
            if isinstance(a, dict)
        ],
        fallback_reasons=[
            str(f["reason"])
            for f in llm.get("fallbacks") or []
            if isinstance(f, dict) and "reason" in f
        ],
        stage_latency=[
            StageLatency(stage=str(k), latency_ms=_num(v))
            for k, v in latency.items()
            if k != "total"
        ],
        retrieved=[
            RetrievedChunk(
                document_id=docs[str(c["id"])],
                chunk_id=str(c["id"]),
                score=float(c.get("score", 0)),
            )
            for c in chunks or []
            if isinstance(c, dict) and str(c.get("id")) in docs
        ],
        prompt_version=prompt if isinstance(prompt, str) else None,
        tokens_in=_num(tokens.get("in")),
        tokens_out=_num(tokens.get("out")),
        usd=float(usd) if isinstance(usd, int | float) and not isinstance(usd, bool) else 0.0,
    )


def encode_cursor(at: datetime, key: str) -> str:
    return base64.urlsafe_b64encode(f"{at.isoformat()}|{key}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        at, key = raw.split("|", 1)
        return datetime.fromisoformat(at), key
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise ValidationFailed("invalid cursor") from None
