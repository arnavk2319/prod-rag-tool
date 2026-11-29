"""T-020: one request_traces row + one log line per request, no content, metrics, RLS.

The service tests use the in-memory writer and MockProvider (no DB, no network); the SQL tests
need TEST_DATABASE_URL (skipped otherwise).
"""

# ruff: noqa: F811
import asyncio
import json
from typing import Any

import psycopg
import pytest
import structlog
from prometheus_client import REGISTRY
from structlog.testing import capture_logs
from test_generation_chain import BAD, GOOD, PARENT, Q, chain, make, passage
from test_policy_tables import dsn  # noqa: F401  (fixture)

from rag_platform.adapters._pg import tx
from rag_platform.adapters.sql_traces import SqlTraceWriter
from rag_platform.domain.ports import RetrievedPassage
from rag_platform.llm.provider import ProviderTimeout, ProviderUnreachable
from rag_platform.services.generation.trace import InMemoryTraceWriter, TraceRecord

LABELS = frozenset({"staff"})
SENTINEL = "SENTINEL-QUESTION-9d2f7a"


def _val(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def traced(script: dict[str, Any], **kw: Any):  # type: ignore[no-untyped-def]
    svc, provider, retr, client = make(script, **kw)
    w = InMemoryTraceWriter()
    svc._traces = w
    return svc, w, client


async def ask(svc, q: str = Q, tenant: str = "t1", **kw):  # type: ignore[no-untyped-def]
    return await svc.answer(q, tenant_id=tenant, user_labels=LABELS, **kw)


# ---- one record per request, all fields --------------------------------------------------


async def test_happy_path_record_has_every_field() -> None:
    svc, w, _ = traced({"a": [GOOD]})
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(trace_id="tid-happy")
    try:
        with capture_logs() as logs:
            r = await ask(svc, message_id="m1")
    finally:
        structlog.contextvars.clear_contextvars()
    (rec,) = w.records
    assert (rec.trace_id, rec.message_id, rec.tenant_id) == ("tid-happy", "m1", "t1")
    assert rec.outcome == r.outcome == "answered" and rec.cache == "bypass"
    assert rec.versions["index"] == "iv1" and rec.versions["chain"]
    assert rec.versions["prompt"].startswith("rag-answer@")
    assert rec.retrieval["chunks"] == [{"id": "c1", "parent_id": "p1", "score": 0.9}]
    assert rec.llm["served_model"] == "a" and rec.llm["fallbacks"] == []
    (att,) = rec.llm["attempts"]
    assert set(att) == {"model", "outcome", "latency_ms", "tokens_in", "tokens_out"}
    assert {"guard", "retrieve", "generate", "total"} <= set(rec.latency_ms)
    assert set(rec.tokens) == {"in", "out", "usd"}
    (line,) = [x for x in logs if x["event"] == "generation"]
    assert line["trace_id"] == "tid-happy" and line["served_model"] == "a"


async def test_generated_trace_id_when_none_bound() -> None:
    svc, w, _ = traced({"a": [GOOD]})
    await ask(svc)
    await ask(svc)
    a, b = w.records
    assert a.trace_id and b.trace_id and a.trace_id != b.trace_id


@pytest.mark.parametrize(
    ("outcome", "script", "served"),
    [
        ("ok", {"a": [GOOD]}, "a"),
        ("timeout", {"a": [ProviderTimeout("x"), ProviderTimeout("x")], "b": [GOOD]}, "b"),
        ("schema_invalid", {"a": ["not json", "not json"], "b": [GOOD]}, "b"),
        ("verify_failed", {"a": [BAD], "b": [GOOD]}, "b"),
        (
            "unreachable",
            {"a": [ProviderUnreachable("x"), ProviderUnreachable("x")], "b": [GOOD]},
            "b",
        ),
    ],
)
async def test_each_attempt_outcome_is_recorded(
    outcome: str, script: dict[str, Any], served: str
) -> None:
    svc, w, _ = traced(script)
    before = _val("rag_llm_requests_total", {"model": "a", "outcome": outcome})
    await ask(svc)
    (rec,) = w.records
    assert rec.llm["attempts"][0]["outcome"] == outcome
    assert rec.llm["served_model"] == served
    if outcome != "ok":
        assert rec.llm["fallbacks"][0] == {"from": "a", "to": "b", "reason": outcome}
    assert _val("rag_llm_requests_total", {"model": "a", "outcome": outcome}) > before


async def test_breaker_open_is_recorded() -> None:
    svc, w, client = traced({"b": [GOOD]})
    for _ in range(2):
        client.breaker("a").record_failure()
    await ask(svc)
    (rec,) = w.records
    assert [a["outcome"] for a in rec.llm["attempts"]] == ["breaker_open", "ok"]
    assert rec.llm["fallbacks"] == [{"from": "a", "to": "b", "reason": "breaker_open"}]


async def test_chain_exhausted_falls_to_fake_and_none_when_no_model() -> None:
    svc, w, _ = traced({"a": [BAD], "b": [BAD]})
    await ask(svc)
    assert w.records[-1].llm["served_model"] == "fake-extractive"
    assert w.records[-1].llm["mode"] == "fallback"
    svc, w, _ = traced({}, gen=False)
    await ask(svc)
    assert w.records[-1].outcome == "evidence_only" and w.records[-1].llm["served_model"] == "none"
    assert w.records[-1].llm["attempts"] == []


async def test_rejected_and_abstained_have_records() -> None:
    svc, w, _ = traced({"a": [GOOD]})
    await ask(svc, q="x" * 100_000)
    assert w.records[-1].outcome == "rejected" and w.records[-1].llm["served_model"] == "none"
    assert w.records[-1].retrieval == {}


async def test_retriever_error_still_writes_an_error_record() -> None:
    class Boom:
        async def retrieve(self, *a, **k):  # type: ignore[no-untyped-def]
            raise RuntimeError("db down")

    svc, w, _ = traced({"a": [GOOD]}, retriever=Boom())
    with pytest.raises(RuntimeError):
        await ask(svc)
    (rec,) = w.records
    assert rec.outcome == "error" and rec.llm["served_model"] == "none"


# ---- failure isolation -------------------------------------------------------------------


async def test_trace_write_failure_does_not_fail_the_request() -> None:
    class Down:
        async def write(self, record: TraceRecord) -> None:
            raise ConnectionError("pg down")

    svc, *_ = make({"a": [GOOD]})
    svc._traces = Down()
    before = _val("rag_trace_write_failed_total", {"reason": "ConnectionError"})
    with capture_logs() as logs:
        r = await ask(svc)
    assert r.outcome == "answered"
    assert _val("rag_trace_write_failed_total", {"reason": "ConnectionError"}) == before + 1
    assert any(x["event"] == "trace_write_failed" for x in logs)


# ---- no content --------------------------------------------------------------------------


async def test_sentinel_question_and_texts_absent_from_record_and_logs() -> None:
    svc, w, _ = traced({"a": [GOOD]})
    with capture_logs() as logs:
        r = await ask(svc, q=f"{SENTINEL} How much are meals reimbursed per day?")
    assert r.answer
    blob = json.dumps([w.records[0].__dict__, logs], default=str)
    for secret in (SENTINEL, r.answer, "reimbursed up to $45", PARENT[:30]):
        assert secret not in blob


# ---- SQL: row under RLS ------------------------------------------------------------------


def _rows(dsn: str, sql: str, *args: Any) -> list[dict[str, Any]]:
    async def go() -> list[dict[str, Any]]:
        async with tx(dsn, tenant_id=str(args[0])) as c:
            return await (await c.execute(sql, args[1:])).fetchall()  # type: ignore[arg-type]

    return asyncio.run(go())


@pytest.mark.integration
def test_sql_row_end_to_end_isolated_and_content_free(dsn: str) -> None:  # noqa: F811
    svc, *_ = make({"a": [BAD], "b": [GOOD]})
    svc._traces = SqlTraceWriter(dsn)
    r = asyncio.run(ask(svc, q=f"{SENTINEL} meals?", tenant="tenant-a", trace_id="tr-1"))
    assert r.outcome == "answered"
    (row,) = _rows(
        dsn, "SELECT * FROM request_traces WHERE llm->>'trace_id' = %s", "tenant-a", "tr-1"
    )
    assert row["tenant_id"] == "tenant-a" and row["outcome"] == "answered"
    assert row["llm"]["served_model"] == "b"
    assert [a["outcome"] for a in row["llm"]["attempts"]] == ["verify_failed", "ok"]
    assert row["llm"]["fallbacks"] == [{"from": "a", "to": "b", "reason": "verify_failed"}]
    assert row["retrieval"]["chunks"][0]["id"] == "c1"
    assert row["versions"]["index"] == "iv1" and "total" in row["latency_ms"]
    text = json.dumps(row, default=str)
    for secret in (SENTINEL, r.answer, "reimbursed up to $45", PARENT[:30]):
        assert secret not in text
    # another tenant's session cannot read it
    assert _rows(dsn, "SELECT 1 FROM request_traces", "tenant-b") == []
    # duplicate trace id is ignored, not an error
    asyncio.run(ask(svc, tenant="tenant-a", trace_id="tr-1"))
    assert len(_rows(dsn, "SELECT 1 FROM request_traces", "tenant-a")) == 1


@pytest.mark.integration
def test_sql_refuses_a_row_for_another_tenant(dsn: str) -> None:  # noqa: F811
    async def go() -> None:
        async with tx(dsn, tenant_id="tenant-a") as c:
            await c.execute(
                "INSERT INTO request_traces (trace_id, tenant_id, outcome) "
                "VALUES ('x','tenant-b','ok')"
            )

    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        asyncio.run(go())


@pytest.mark.integration
def test_sql_writer_down_does_not_fail_request(dsn: str) -> None:  # noqa: F811
    svc, *_ = make({"a": [GOOD]})
    svc._traces = SqlTraceWriter("postgresql://nobody@127.0.0.1:1/none")
    assert asyncio.run(ask(svc)).outcome == "answered"


def test_chain_helper_is_importable() -> None:
    assert chain().version and isinstance(passage(), RetrievedPassage)


# ---- boundaries: id, chunk cap, timeout, conflict ----------------------------------------


@pytest.mark.parametrize(
    ("raw", "kept"),
    [("ok-id_1.2", True), ("a" * 64, True), ("a" * 65, False), ("bad id", False), ("", False)],
)
def test_clean_trace_id_bounds(raw: str, kept: bool) -> None:
    from rag_platform.services.generation.trace import clean_trace_id

    out = clean_trace_id(raw)
    assert (out == raw) is kept and 1 <= len(out) <= 64


def test_row_key_is_tenant_scoped() -> None:
    from rag_platform.services.generation.trace import row_key

    assert row_key("a", "t") != row_key("b", "t") and row_key("a", "t") == row_key("a", "t")


async def test_chunks_capped_with_total() -> None:
    from test_generation_chain import FixedRetriever

    from rag_platform.trace_settings import TraceSettings

    ps = [passage(pid=f"p{i}") for i in range(7)]
    svc, w, _ = traced({"a": [GOOD]}, retriever=FixedRetriever(ps))
    svc._trace_settings = TraceSettings(trace_max_chunks=3)
    await ask(svc, retrieval_only=True)
    r = w.records[0].retrieval
    assert len(r["chunks"]) == 3 and r["chunks_total"] == 7


async def test_hung_write_times_out_and_is_counted() -> None:
    from rag_platform.trace_settings import TraceSettings

    class Hung:
        async def write(self, record: TraceRecord) -> None:
            await asyncio.sleep(5)

    svc, *_ = make({"a": [GOOD]})
    svc._traces = Hung()
    svc._trace_settings = TraceSettings(trace_write_timeout_s=0.1)
    before = _val("rag_trace_write_failed_total", {"reason": "timeout"})
    assert (await asyncio.wait_for(ask(svc), 2)).outcome == "answered"
    assert _val("rag_trace_write_failed_total", {"reason": "timeout"}) == before + 1


def test_trace_settings_bounds() -> None:
    from pydantic import ValidationError

    from rag_platform.trace_settings import TraceSettings

    for kw in (
        {"trace_write_timeout_s": 0},
        {"trace_write_timeout_s": 99},
        {"trace_max_chunks": 0},
    ):
        with pytest.raises(ValidationError):
            TraceSettings(**kw)


# ---- read path: caller-visible ids -------------------------------------------------------


@pytest.mark.integration
def test_sql_access_round_trip_isolation_list_and_legacy_rows(dsn: str) -> None:  # noqa: F811
    from rag_platform.adapters import sql_access

    svc, *_ = make({"a": [GOOD] * 4})
    svc._traces = SqlTraceWriter(dsn)
    for t in ("tr-a1", "tr-a2"):
        asyncio.run(ask(svc, tenant="tenant-a", trace_id=t))
    asyncio.run(ask(svc, tenant="tenant-b", trace_id="tr-b1"))
    with psycopg.connect(dsn) as c:  # a legacy row: raw id, no llm.trace_id
        c.execute(
            "INSERT INTO request_traces (trace_id, tenant_id, outcome) "
            "VALUES ('legacy-1', 'tenant-a', 'answered')"
        )

    async def go(tenant: str, fn: str, *a: Any) -> Any:
        async with tx(dsn, tenant_id=tenant) as c:
            return await getattr(sql_access, fn)(c, tenant, *a)

    row = asyncio.run(go("tenant-a", "get_trace", "tr-a1"))
    assert row["trace_id"] == "tr-a1" and row["tenant_id"] == "tenant-a"
    assert asyncio.run(go("tenant-b", "get_trace", "tr-a1")) is None
    assert asyncio.run(go("tenant-a", "get_trace", "tr-b1")) is None
    assert asyncio.run(go("tenant-a", "get_trace", "not a valid id!")) is None
    legacy = asyncio.run(go("tenant-a", "get_trace", "legacy-1"))
    assert legacy["trace_id"] == "legacy-1"
    ids = {r["trace_id"] for r in asyncio.run(go("tenant-a", "list_traces", 10))}
    assert ids == {"tr-a1", "tr-a2", "legacy-1"}
