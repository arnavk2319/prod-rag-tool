"""request_traces row -> TraceDetail. Tolerant: the jsonb shapes are finalised by T-026/T-027."""

from typing import Any

from rag_platform.api.schemas import CacheStatus, StageLatency, TraceDetail


def _num(v: Any) -> int:
    return int(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0


def trace_detail(row: dict[str, Any]) -> TraceDetail:
    latency = row.get("latency_ms") or {}
    llm = row.get("llm") or {}
    cache = row.get("cache")
    served = llm.get("served_model") if isinstance(llm, dict) else None
    stages = [
        StageLatency(stage=str(k), latency_ms=_num(v))
        for k, v in (latency.items() if isinstance(latency, dict) else [])
        if k != "total"
    ]
    return TraceDetail(
        trace_id=row["trace_id"],
        message_id=row.get("message_id"),
        at=row["at"],
        outcome=row["outcome"],
        served_model=served if isinstance(served, str) else None,
        cache=CacheStatus(cache) if cache in {c.value for c in CacheStatus} else CacheStatus.bypass,
        latency_ms=_num(latency.get("total")) if isinstance(latency, dict) else 0,
        attempts=[],
        fallback_reasons=[],
        stage_latency=stages,
        retrieved=[],
    )
