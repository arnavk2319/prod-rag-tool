"""Per-request trace record (ADR-0003 D-21): ids, scores, versions, models, tokens, latencies.

Deliberately has no field that can hold a question, answer or passage text; every value is an id,
a number, a version string, a model name or an enum. The writer port is implemented over
Postgres in `adapters/sql_traces.py` and by an in-memory fake for tests and evals.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol

from rag_platform.llm.wrapper import Attempt


class TraceConflict(Exception):
    """A row with the same tenant-scoped key already exists; nothing was written."""


_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


def clean_trace_id(raw: str | None) -> str:
    """Caller-supplied trace ids are bounded (<= 64 chars of [A-Za-z0-9._-]); else generated."""
    return raw if raw and _ID.fullmatch(raw) else uuid.uuid4().hex


_NS = uuid.UUID("6f1c2b0e-5a4d-4c3e-9b7a-2d8e1f0a7c11")


def row_key(tenant_id: str, trace_id: str) -> str:
    """Primary key stored for a trace: scoped by tenant so another tenant cannot claim an id."""
    return uuid.uuid5(_NS, f"{tenant_id}:{trace_id}").hex


@dataclass(frozen=True)
class TraceRecord:
    trace_id: str
    tenant_id: str
    outcome: str  # answered | abstained | evidence_only | rejected | error
    message_id: str | None = None
    cache: str = "bypass"  # hit | miss | bypass (no answer cache is wired yet: always bypass)
    versions: dict[str, Any] = field(default_factory=dict)
    retrieval: dict[str, Any] = field(default_factory=dict)
    llm: dict[str, Any] = field(default_factory=dict)
    tokens: dict[str, Any] = field(default_factory=dict)
    latency_ms: dict[str, int] = field(default_factory=dict)


class TraceWriter(Protocol):
    async def write(self, record: TraceRecord) -> None: ...


class InMemoryTraceWriter:
    def __init__(self) -> None:
        self.records: list[TraceRecord] = []

    async def write(self, record: TraceRecord) -> None:
        self.records.append(record)


def attempt_dict(a: Attempt) -> dict[str, Any]:
    return {
        "model": a.model,
        "outcome": a.outcome,
        "latency_ms": a.latency_ms,
        "tokens_in": a.tokens_in,
        "tokens_out": a.tokens_out,
    }


def fallbacks(attempts: list[Attempt]) -> list[dict[str, str]]:
    """Each step from a failed attempt to the next one, with the failure as the reason."""
    return [
        {"from": prev.model, "to": nxt.model, "reason": prev.outcome}
        for prev, nxt in zip(attempts, attempts[1:], strict=False)
        if prev.outcome != "ok"
    ]
