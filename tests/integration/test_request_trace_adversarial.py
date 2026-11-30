"""T-020 adversarial probes: no content in rows, logs, metrics or error fields; RLS; trace id
handling; metric cardinality; concurrency; writer failure injection; size bounds.

Service tests use MockProvider and the in-memory writer. SQL tests need TEST_DATABASE_URL.
(The four defects found here are fixed; their xfail markers were removed.)
"""

# ruff: noqa: F811
import asyncio
import json
import logging
import secrets
from typing import Any

import psycopg
import pytest
import structlog
from prometheus_client import REGISTRY, generate_latest
from structlog.testing import capture_logs
from test_generation_chain import BAD, GOOD, PARENT, Q, make, passage, reply
from test_policy_tables import dsn  # noqa: F401  (fixture)

from rag_platform.adapters._pg import tx
from rag_platform.adapters.sql_traces import SqlTraceWriter
from rag_platform.llm.provider import ProviderTimeout, ProviderUnreachable
from rag_platform.services.generation.rewrite import Turn
from rag_platform.services.generation.trace import InMemoryTraceWriter, TraceRecord

LABELS = frozenset({"staff"})
S_Q, S_H, S_P, S_A, S_E = (
    "SENTINEL-QUESTION-aa11",
    "SENTINEL-HISTORY-bb22",
    "SENTINEL-PASSAGE-cc33",
    "SENTINEL-ANSWER-dd44",
    "SENTINEL-ERROR-ee55",
)
ALL = (S_Q, S_H, S_P, S_A, S_E)


def _val(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def traced(script: dict[str, Any], **kw: Any):  # type: ignore[no-untyped-def]
    svc, provider, retr, client = make(script, **kw)
    w = InMemoryTraceWriter()
    svc._traces = w
    return svc, w, client


async def ask(svc, q: str = Q, tenant: str = "t1", **kw):  # type: ignore[no-untyped-def]
    return await svc.answer(q, tenant_id=tenant, user_labels=LABELS, **kw)


def _everything(w: InMemoryTraceWriter, logs: list[Any], caplog: Any) -> str:
    return json.dumps(
        [[r.__dict__ for r in w.records], logs, caplog.text, generate_latest().decode()],
        default=str,
    )


# ---- sentinels everywhere ----------------------------------------------------------------


async def test_sentinels_in_question_history_passage_answer_never_leak(caplog) -> None:  # type: ignore[no-untyped-def]
    text = f"{PARENT} {S_P}"
    from test_generation_chain import FixedRetriever

    out = reply(text=f"Meals are reimbursed up to $45 per day. {S_A}")
    svc, w, _ = traced({"a": [out]}, retriever=FixedRetriever([passage(text=text)]))
    caplog.set_level(logging.DEBUG)
    with capture_logs() as logs:
        r = await ask(
            svc,
            q=f"{S_Q} {Q}",
            history=[Turn("user", f"{S_H} earlier"), Turn("assistant", f"{S_H} reply")],
        )
    blob = _everything(w, logs, caplog)
    assert r.outcome in ("answered", "abstained")
    for s in (S_Q, S_H, S_P, S_A):
        assert s not in blob, s


@pytest.mark.parametrize("where", ["retrieval", "provider_timeout", "provider_unreachable"])
async def test_sentinel_in_error_strings_never_leaks(where: str, caplog) -> None:  # type: ignore[no-untyped-def]
    class Boom:
        async def retrieve(self, *a, **k):  # type: ignore[no-untyped-def]
            raise RuntimeError(f"db said {S_E}")

    caplog.set_level(logging.DEBUG)
    if where == "retrieval":
        svc, w, _ = traced({"a": [GOOD]}, retriever=Boom())
    elif where == "provider_timeout":
        svc, w, _ = traced({"a": [ProviderTimeout(S_E)] * 2, "b": [GOOD]})
    else:
        svc, w, _ = traced({"a": [ProviderUnreachable(S_E)] * 2, "b": [GOOD]})
    with capture_logs() as logs:
        try:
            await ask(svc)
        except RuntimeError:
            assert where == "retrieval"
    assert S_E not in _everything(w, logs, caplog)


async def test_writer_error_message_never_leaks_into_log_or_metric(caplog) -> None:  # type: ignore[no-untyped-def]
    class Down:
        async def write(self, record: TraceRecord) -> None:
            raise ValueError(f"bad row {S_Q} {S_E}")

    svc, *_ = make({"a": [GOOD]})
    svc._traces = Down()
    caplog.set_level(logging.DEBUG)
    with capture_logs() as logs:
        await ask(svc, q=f"{S_Q} {Q}")
    assert S_E not in json.dumps(logs, default=str) + caplog.text + generate_latest().decode()
    assert S_Q not in json.dumps(logs, default=str) + caplog.text


# ---- outcomes for every path -------------------------------------------------------------


async def test_weak_retrieval_abstain_row() -> None:
    from test_generation_chain import FixedRetriever

    svc, w, _ = traced({"a": [GOOD]}, retriever=FixedRetriever([], weak=True))
    r = await ask(svc)
    (rec,) = w.records
    assert r.outcome == rec.outcome == "abstained"
    assert rec.llm["served_model"] == "none" and rec.llm["attempts"] == []
    assert rec.retrieval["status"] == "weak" and rec.retrieval["chunks"] == []
    assert rec.versions["index"] == "iv1"


async def test_evidence_only_row_has_chunks_and_no_attempts() -> None:
    svc, w, _ = traced({"a": [GOOD]})
    r = await ask(svc, retrieval_only=True)
    (rec,) = w.records
    assert r.outcome == rec.outcome == "evidence_only"
    assert rec.llm["attempts"] == [] and rec.retrieval["chunks"]
    assert rec.tokens == {"in": 0, "out": 0, "usd": 0}


async def test_guard_rejection_row_has_no_retrieval_and_zero_tokens() -> None:
    svc, w, _ = traced({"a": [GOOD]})
    await ask(svc, q="x" * 100_000)
    (rec,) = w.records
    assert rec.outcome == "rejected" and rec.retrieval == {} and rec.tokens["in"] == 0
    assert "retrieve" not in rec.latency_ms and "guard" in rec.latency_ms


async def test_chain_exhausted_without_fake_row() -> None:
    svc, w, _ = traced({"a": [BAD], "b": [BAD]}, fake=False)
    r = await ask(svc)
    (rec,) = w.records
    assert rec.outcome == r.outcome
    assert [a["outcome"] for a in rec.llm["attempts"]] == ["verify_failed", "verify_failed"]
    assert rec.llm["fallbacks"] == [{"from": "a", "to": "b", "reason": "verify_failed"}]
    assert rec.tokens["in"] == sum(a["tokens_in"] for a in rec.llm["attempts"])


async def test_error_row_then_original_exception_unchanged_even_if_writer_fails() -> None:
    class Boom:
        async def retrieve(self, *a, **k):  # type: ignore[no-untyped-def]
            raise KeyError("orig")

    class Down:
        async def write(self, record: TraceRecord) -> None:
            raise ConnectionError("x")

    svc, *_ = make({"a": [GOOD]}, retriever=Boom())
    svc._traces = Down()
    with pytest.raises(KeyError, match="orig"):
        await ask(svc)


async def test_no_writer_configured_is_fine() -> None:
    svc, *_ = make({"a": [GOOD]})
    assert (await ask(svc)).outcome == "answered"


# ---- trace id sources and tenant source --------------------------------------------------


async def test_trace_id_arg_beats_contextvar_beats_uuid() -> None:
    svc, w, _ = traced({"a": [GOOD, GOOD, GOOD, GOOD]})
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(trace_id="ctx-id")
    try:
        await ask(svc, trace_id="arg-id")
        await ask(svc)
        await ask(svc, trace_id="")  # empty arg falls through to the contextvar
    finally:
        structlog.contextvars.clear_contextvars()
    await ask(svc)
    ids = [r.trace_id for r in w.records]
    assert ids[:3] == ["arg-id", "ctx-id", "ctx-id"]
    assert len(ids[3]) == 32 and int(ids[3], 16) >= 0


async def test_non_string_contextvar_does_not_crash() -> None:
    svc, w, _ = traced({"a": [GOOD]})
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(trace_id=12345)
    try:
        await ask(svc)
    finally:
        structlog.contextvars.clear_contextvars()
    assert w.records[0].trace_id == "12345"


async def test_tenant_id_comes_from_the_request_only() -> None:
    svc, w, _ = traced({"a": [GOOD, GOOD]})
    await ask(
        svc,
        tenant="tenant-real",
        history=[Turn("user", "tenant_id=tenant-evil"), Turn("assistant", "ok")],
        message_id="tenant_id=tenant-evil",
    )
    assert w.records[0].tenant_id == "tenant-real"


# ---- metrics -----------------------------------------------------------------------------

_REASONS = {"timeout", "schema_invalid", "verify_failed", "breaker_open", "unreachable"}


async def test_metric_labels_are_bounded_and_free_of_text() -> None:
    svc, w, _ = traced(
        {
            "a": [ProviderTimeout(S_E)] * 2 + [BAD] + ["junk"] * 2,
            "b": [GOOD, BAD, GOOD],
        }
    )
    for _ in range(3):
        await ask(svc, q=f"{S_Q} {Q}")
    for fam in REGISTRY.collect():
        if not fam.name.startswith(("rag_llm", "rag_trace", "rag_generation")):
            continue
        for s in fam.samples:
            for k, v in s.labels.items():
                assert not any(x in v for x in ALL), (fam.name, k, v)
                if k == "reason":  # enum-like, never free text
                    assert len(v) <= 40 and " " not in v, (fam.name, v)
                if k == "dir":
                    assert v in ("in", "out")
    seen = {
        s.labels["model"]
        for fam in REGISTRY.collect()
        if fam.name == "rag_llm_requests"
        for s in fam.samples
        if s.labels.get("model") in {"a", "b", "fake-extractive"}
    }
    assert {"a", "b"} <= seen


async def test_metrics_increment_per_attempt() -> None:
    svc, w, _ = traced({"a": [BAD], "b": [GOOD]})
    before = {
        "tok": _val("rag_llm_tokens_total", {"model": "b", "dir": "out"}),
        "lat": _val("rag_llm_latency_seconds_count", {"model": "a"}),
        "fb": _val("rag_llm_fallback_total", {"from": "a", "to": "b", "reason": "verify_failed"}),
    }
    await ask(svc)
    (rec,) = w.records
    assert _val("rag_llm_latency_seconds_count", {"model": "a"}) == before["lat"] + 1
    assert (
        _val("rag_llm_fallback_total", {"from": "a", "to": "b", "reason": "verify_failed"})
        == before["fb"] + 1
    )
    b_out = rec.llm["attempts"][1]["tokens_out"]
    assert _val("rag_llm_tokens_total", {"model": "b", "dir": "out"}) == before["tok"] + b_out


# ---- failure injection -------------------------------------------------------------------


@pytest.mark.parametrize(
    "exc",
    [
        ConnectionError("down"),
        TimeoutError("slow"),
        psycopg.errors.SerializationFailure("ser"),
        psycopg.OperationalError("op"),
        ValueError("bad json"),
    ],
)
async def test_writer_failures_never_fail_request_and_count(exc: Exception) -> None:
    class Down:
        async def write(self, record: TraceRecord) -> None:
            raise exc

    svc, *_ = make({"a": [GOOD]})
    svc._traces = Down()
    name = type(exc).__name__
    reason = "timeout" if isinstance(exc, TimeoutError) else name
    before = _val("rag_trace_write_failed_total", {"reason": reason})
    with capture_logs() as logs:
        r = await ask(svc)
    assert r.outcome == "answered"
    assert _val("rag_trace_write_failed_total", {"reason": reason}) == before + 1
    (ev,) = [x for x in logs if x["event"] == "trace_write_failed"]
    assert ev["error"] == name and ev["reason"] == reason
    assert set(ev) <= {"event", "log_level", "trace_id", "error", "reason"}


async def test_hung_writer_does_not_hang_request() -> None:
    class Hung:
        async def write(self, record: TraceRecord) -> None:
            await asyncio.sleep(5)

    from rag_platform.trace_settings import TraceSettings

    svc, *_ = make({"a": [GOOD]})
    svc._traces = Hung()
    svc._trace_settings = TraceSettings(trace_write_timeout_s=0.2)
    r = await asyncio.wait_for(ask(svc), timeout=1.0)
    assert r.outcome == "answered"


async def test_retrieval_chunk_list_is_bounded() -> None:
    from test_generation_chain import FixedRetriever

    ps = [passage(pid=f"p{i}") for i in range(2000)]
    svc, w, _ = traced({"a": [GOOD]}, retriever=FixedRetriever(ps))
    await ask(svc, retrieval_only=True)
    assert len(w.records[0].retrieval["chunks"]) <= 200


# ---- evals -------------------------------------------------------------------------------


def test_case_runs_json_is_deterministic_and_content_free() -> None:
    from pathlib import Path

    from evals.metrics_answer import answer_cases

    root = Path(__file__).resolve().parents[2]
    a, b = answer_cases(root), answer_cases(root)
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    for r in a.values():
        assert set(r) == {"outcome", "served_model", "attempts"}
        for att in r["attempts"]:
            assert att["latency_ms"] == 0 and set(att) == {
                "model", "outcome", "latency_ms", "tokens_in", "tokens_out"
            }  # fmt: skip


# ---- SQL ---------------------------------------------------------------------------------


def _q(dsn: str, tenant: str | None, sql: str, *args: Any) -> list[dict[str, Any]]:
    async def go() -> list[dict[str, Any]]:
        async with tx(dsn, tenant_id=tenant) as c:
            cur = await c.execute(sql, args)
            return await cur.fetchall() if cur.description else []

    return asyncio.run(go())


def _rec(tid: str, tenant: str, **kw: Any) -> TraceRecord:
    return TraceRecord(trace_id=tid, tenant_id=tenant, outcome="answered", **kw)


@pytest.mark.integration
def test_sql_rls_read_update_delete(dsn: str) -> None:  # noqa: F811
    w = SqlTraceWriter(dsn)
    asyncio.run(w.write(_rec("r1", "tenant-a")))
    assert len(_q(dsn, "tenant-a", "SELECT 1 FROM request_traces")) == 1
    assert _q(dsn, "tenant-b", "SELECT 1 FROM request_traces") == []
    assert _q(dsn, None, "SELECT 1 FROM request_traces") == []
    for stmt in ("UPDATE request_traces SET outcome='x'", "DELETE FROM request_traces"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            _q(dsn, "tenant-a", stmt)


@pytest.mark.integration
def test_sql_injection_like_ids_stored_verbatim(dsn: str) -> None:  # noqa: F811
    evil = "x'); DROP TABLE request_traces;--"
    asyncio.run(SqlTraceWriter(dsn).write(_rec(evil, "tenant-a")))
    (row,) = _q(dsn, "tenant-a", "SELECT llm->>'trace_id' AS t FROM request_traces")
    assert row["t"] == evil


@pytest.mark.integration
def test_sql_service_tenant_comes_from_request(dsn: str) -> None:  # noqa: F811
    svc, *_ = make({"a": [GOOD]})
    svc._traces = SqlTraceWriter(dsn)
    asyncio.run(ask(svc, tenant="tenant-a", trace_id="t-req", message_id="tenant-b"))
    assert len(_q(dsn, "tenant-a", "SELECT 1 FROM request_traces")) == 1
    assert _q(dsn, "tenant-b", "SELECT 1 FROM request_traces") == []


@pytest.mark.integration
def test_sql_duplicate_id_same_tenant_first_write_wins(dsn: str) -> None:  # noqa: F811
    w = SqlTraceWriter(dsn)
    asyncio.run(w.write(TraceRecord("d1", "tenant-a", "answered")))
    from rag_platform.services.generation.trace import TraceConflict

    with pytest.raises(TraceConflict):
        asyncio.run(w.write(TraceRecord("d1", "tenant-a", "abstained")))
    (row,) = _q(dsn, "tenant-a", "SELECT outcome FROM request_traces")
    assert row["outcome"] == "answered"


@pytest.mark.integration
def test_sql_tenant_cannot_suppress_another_tenants_trace(dsn: str) -> None:  # noqa: F811
    w = SqlTraceWriter(dsn)
    asyncio.run(w.write(TraceRecord("shared", "tenant-b", "answered")))  # B claims first
    asyncio.run(w.write(TraceRecord("shared", "tenant-a", "answered")))  # A's is dropped
    assert len(_q(dsn, "tenant-a", "SELECT 1 FROM request_traces")) == 1


@pytest.mark.integration
def test_sql_same_tenant_repeat_raises_conflict_other_tenant_unaffected(dsn: str) -> None:  # noqa: F811
    from rag_platform.services.generation.trace import TraceConflict

    w = SqlTraceWriter(dsn)
    asyncio.run(w.write(TraceRecord("shared", "tenant-b", "answered")))
    asyncio.run(w.write(TraceRecord("shared", "tenant-a", "answered")))
    with pytest.raises(TraceConflict):
        asyncio.run(w.write(TraceRecord("shared", "tenant-a", "answered")))
    assert [
        r["tenant_id"] for r in _q(dsn, "tenant-b", "SELECT tenant_id FROM request_traces")
    ] == ["tenant-b"]
    row = _q(dsn, "tenant-a", "SELECT llm FROM request_traces")[0]
    assert row["llm"]["trace_id"] == "shared"


@pytest.mark.integration
def test_sql_concurrent_requests_write_distinct_rows(dsn: str) -> None:  # noqa: F811
    svc, *_ = make({"a": [GOOD] * 40})
    svc._traces = SqlTraceWriter(dsn)

    async def go() -> None:
        await asyncio.gather(
            *(ask(svc, tenant=f"tenant-{i % 4}", trace_id=f"par-{i}") for i in range(20))
        )

    asyncio.run(go())
    for k in range(4):
        rows = _q(
            dsn, f"tenant-{k}", "SELECT llm->>'trace_id' AS trace_id, tenant_id FROM request_traces"
        )
        assert sorted(r["trace_id"] for r in rows) == sorted(
            f"par-{i}" for i in range(20) if i % 4 == k
        )
        assert {r["tenant_id"] for r in rows} == {f"tenant-{k}"}


@pytest.mark.integration
def test_sql_huge_json_roundtrips(dsn: str) -> None:  # noqa: F811
    att = [{"model": "a", "outcome": "ok", "latency_ms": 1, "tokens_in": 1, "tokens_out": 1}] * 5000
    chunks = [{"id": f"c{i}", "parent_id": "p", "score": 0.5} for i in range(5000)]
    rec = _rec("big", "tenant-a", llm={"attempts": att}, retrieval={"chunks": chunks})
    asyncio.run(SqlTraceWriter(dsn).write(rec))
    (row,) = _q(dsn, "tenant-a", "SELECT llm, retrieval FROM request_traces")
    assert len(row["llm"]["attempts"]) == 5000 and len(row["retrieval"]["chunks"]) == 5000


@pytest.mark.integration
@pytest.mark.parametrize(
    "tid", ["x" * 5000, "nul\x00byte", "line\nbreak", "ünï-コード", " "], ids=str
)
def test_sql_odd_trace_ids_never_fail_request(dsn: str, tid: str) -> None:  # noqa: F811
    svc, *_ = make({"a": [GOOD]})
    svc._traces = SqlTraceWriter(dsn)
    with capture_logs() as logs:
        r = asyncio.run(ask(svc, tenant="tenant-a", trace_id=tid))
    assert r.outcome == "answered"
    rows = _q(dsn, "tenant-a", "SELECT trace_id FROM request_traces")
    failed = any(x["event"] == "trace_write_failed" for x in logs)
    assert bool(rows) != failed  # either stored or counted as failed, never silently lost


@pytest.mark.integration
def test_sql_oversized_trace_id_still_yields_a_row(dsn: str) -> None:  # noqa: F811
    svc, *_ = make({"a": [GOOD]})
    svc._traces = SqlTraceWriter(dsn)
    asyncio.run(ask(svc, tenant="tenant-a", trace_id=secrets.token_urlsafe(30000)))
    assert len(_q(dsn, "tenant-a", "SELECT 1 FROM request_traces")) == 1


@pytest.mark.integration
def test_sql_blank_tenant_is_counted_not_raised(dsn: str) -> None:  # noqa: F811
    svc, *_ = make({"a": [GOOD]})
    svc._traces = SqlTraceWriter(dsn)
    before = _val("rag_trace_write_failed_total", {"reason": "ValidationFailed"})
    assert asyncio.run(ask(svc, tenant=" ")).outcome == "answered"
    assert _val("rag_trace_write_failed_total", {"reason": "ValidationFailed"}) == before + 1


@pytest.mark.integration
def test_sql_row_never_contains_sentinels(dsn: str) -> None:  # noqa: F811
    svc, *_ = make({"a": [reply(text=f"Meals are reimbursed up to $45 per day. {S_A}")]})
    svc._traces = SqlTraceWriter(dsn)
    asyncio.run(
        ask(
            svc,
            q=f"{S_Q} {Q}",
            tenant="tenant-a",
            history=[Turn("user", S_H)],
            trace_id="s1",
        )
    )
    (row,) = _q(dsn, "tenant-a", "SELECT * FROM request_traces")
    text = json.dumps(row, default=str)
    assert not any(s in text for s in ALL)
