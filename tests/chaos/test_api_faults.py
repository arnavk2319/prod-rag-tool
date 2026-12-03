"""Chat API under fault: real Postgres (TEST_DATABASE_URL), real retrieval, scripted provider.

Every failure must come back as the T-002 error envelope (`{"error": {code, message, request_id}}`,
code in the contract enum, no stack trace, no connection string), and every degraded success must
be visible in the response (`answer_status`, `served_model`) and in metrics.
"""

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from retrieval_helpers import EMB, OverlapReranker, service  # type: ignore[import-not-found]
from structlog.testing import capture_logs
from test_generation_chain import GOOD, Policies, chain  # type: ignore[import-not-found]

from rag_platform.adapters.sql_traces import SqlTraceWriter
from rag_platform.api import limits_deps
from rag_platform.api.app import create_app
from rag_platform.api.chat_deps import get_generation_service
from rag_platform.api.security import get_user_store
from rag_platform.auth.seed import seed as seed_users
from rag_platform.generation_settings import GenerationSettings
from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.llm import LLMClient
from rag_platform.llm.provider import ProviderTimeout, ProviderTransient
from rag_platform.services.generation.service import GenerationService
from rag_platform.settings import get_settings
from tests.api.test_chat_db import Env as BaseEnv
from tests.api.test_chat_db import _docs, _nosleep  # noqa: PLC2701
from tests.auth_helpers import TENANT_A, bearer, lazy_bearer
from tests.chaos.conftest import Delta
from tests.chaos.test_kv_faults import ToxicKV
from tests.chaos.test_llm_faults import FailingTraces

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("dsn")]
Q = "How much are meals reimbursed per day?"
VIEWER = lazy_bearer("viewer", TENANT_A)
ERROR_CODES = {
    "unauthenticated", "forbidden", "not_found", "validation_failed", "conflict",
    "rate_limited", "payload_too_large", "dependency_unavailable", "internal_error",
}  # fmt: skip


def assert_envelope(r: Any, status: int | None = None) -> dict[str, Any]:
    """The T-002 contract: one error object, a contract code, a request id, nothing internal."""
    assert r.status_code >= 400 and (status is None or r.status_code == status), r.text
    body = r.json()
    assert set(body) == {"error"}
    err = body["error"]
    assert {"code", "message", "request_id"} <= set(err) and err["code"] in ERROR_CODES
    assert err["request_id"] and r.headers["X-Request-ID"] == err["request_id"]
    low = r.text.lower()
    for leak in ("traceback", 'file "', "psycopg", "postgresql://", "password", "secret", "host="):
        assert leak not in low, leak
    return body


class Env(BaseEnv):
    pass


@pytest.fixture
def env(dsn: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    get_settings.cache_clear()
    get_user_store.cache_clear()
    seed_users(dsn)
    _docs(dsn)
    e = Env(dsn)
    retrieval, _ = service(dsn, OverlapReranker(), min_score=1.0)
    e.svc = GenerationService(  # type: ignore[attr-defined]
        retrieval,
        LLMClient(chain(True), e.provider, sleep=_nosleep),
        policies=Policies(EMB.model_id, EMB.embedder_version),  # type: ignore[arg-type]
        settings=GenerationSettings(),
        guard_settings=GuardrailSettings(),
        traces=SqlTraceWriter(dsn),
    )
    app = create_app()
    app.dependency_overrides[get_generation_service] = lambda: e.svc  # type: ignore[attr-defined]
    e.client = TestClient(app, raise_server_exceptions=False)
    yield e
    get_settings.cache_clear()


def test_providers_all_down_chat_answers_via_fake_extractive_and_says_so(env: Env) -> None:
    gen = Delta("rag_generation_total", outcome="answered", mode="fallback")
    llm = Delta("rag_llm_requests_total", model="a", outcome="timeout")
    env.script([ProviderTimeout()] * 8)
    cid = env.chat()
    r = env.ask(cid)
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["answer_status"] == "answered" and m["served_model"] == "fake-extractive"
    assert m["citations"] and m["cache"] in ("miss", "bypass")
    t = env.client.get(f"/v1/chats/{cid}/messages/{m['id']}/trace", headers=VIEWER).json()
    assert [a["outcome"] for a in t["attempts"]][:2] == ["timeout", "timeout"]
    assert t["served_model"] == "fake-extractive"
    assert gen.value == 1 and llm.value >= 1


def test_fallback_answer_is_never_cached(env: Env) -> None:
    env.script([ProviderTransient("http 503")] * 12)
    cid1, cid2 = env.chat(), env.chat()
    assert env.ask(cid1).json()["cache"] in ("miss", "bypass")
    assert env.ask(cid2).json()["cache"] != "hit"  # degraded results are not stored


def test_kill_switch_evidence_only_reports_banner_and_metric(env: Env) -> None:
    gen = Delta("rag_generation_total", outcome="evidence_only", mode="evidence_only")
    env.script([GOOD])
    admin = bearer("admin", TENANT_A)
    env.client.put("/v1/admin/flags/generation_enabled", json={"value": False}, headers=admin)
    m = env.ask(env.chat()).json()
    assert m["answer_status"] == "evidence_only" and "No answer was generated" in m["content"]
    assert m["cache"] == "bypass" and env.provider.calls == [] and gen.value == 1


def test_redis_down_chat_still_answers_cache_misses_and_limits_hold(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RATE_LIMIT_USER_RPM", "4")  # in-process fallback: 2 per user
    get_settings.cache_clear()
    state = limits_deps.build_limits(ToxicKV(ConnectionRefusedError("redis down")))
    monkeypatch.setattr(limits_deps, "_state", lambda: state)
    rej = Delta("rag_limit_rejected_total", reason="user_rate")
    miss = Delta("rag_cache_total", layer="answer", result="miss")
    env.script([GOOD] * 6)
    cid = env.chat()
    first = env.ask(cid)
    assert first.status_code == 200 and first.json()["answer_status"] == "answered"
    assert first.json()["cache"] == "miss" and miss.value >= 1  # cache bypassed as a miss
    codes = [env.ask(cid).status_code for _ in range(3)]
    assert 429 in codes  # limits stay on while Redis is down
    r = next(x for x in (env.ask(cid) for _ in range(2)) if x.status_code == 429)
    body = assert_envelope(r, 429)
    assert body["error"]["code"] == "rate_limited" and int(r.headers["Retry-After"]) >= 1
    assert rej.value >= 1


def test_trace_write_failure_does_not_fail_the_chat_request(env: Env) -> None:
    d = Delta("rag_trace_write_failed_total", reason="RuntimeError")
    env.svc._traces = FailingTraces(RuntimeError("db down"))  # type: ignore[attr-defined]  # noqa: SLF001
    env.script([GOOD])
    r = env.ask(env.chat())
    assert r.status_code == 200 and r.json()["answer_status"] == "answered"
    assert r.json()["trace_id"] and d.value == 1


def test_retrieval_failure_is_the_envelope_and_logs_class_not_text(env: Env) -> None:
    class Boom:
        async def retrieve(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError(f"index exploded for: {Q}")

    env.svc._retriever = Boom()  # type: ignore[attr-defined]  # noqa: SLF001
    with capture_logs() as logs:
        r = env.ask(env.chat())
    body = assert_envelope(r, 500)
    assert body["error"]["code"] == "internal_error" and "exploded" not in r.text
    assert Q not in json.dumps(logs, default=str)


def test_malformed_provider_json_never_reaches_the_user(env: Env) -> None:
    env.script(["<<<garbage>>>", "{", "[]", "{}"] * 2)
    r = env.ask(env.chat())
    assert r.status_code == 200 and "garbage" not in r.text
    assert r.json()["served_model"] == "fake-extractive"


# --- database faults ------------------------------------------------------------------------------


def _point_database(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setenv("DATABASE_URL", url)
    get_settings.cache_clear()


def test_database_unavailable_returns_the_envelope_without_internals(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = env.chat()
    _point_database(monkeypatch, "postgresql+psycopg://rag:s3cret@127.0.0.1:1/rag")
    with capture_logs() as logs:
        r = env.client.get(f"/v1/chats/{cid}", headers=VIEWER)
    assert_envelope(r)
    assert "s3cret" not in json.dumps(logs, default=str) and "s3cret" not in r.text


def test_database_unavailable_is_503_dependency_unavailable(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    _point_database(monkeypatch, "postgresql+psycopg://rag:rag@127.0.0.1:1/rag")
    r = env.client.get("/v1/chats", headers=VIEWER)
    assert r.status_code == 503 and r.json()["error"]["code"] == "dependency_unavailable"


def _slow_session(monkeypatch: pytest.MonkeyPatch, dsn: str) -> None:
    """A real statement timeout: the app's connection gets statement_timeout=150ms and the
    session lookup runs pg_sleep(5). Bounded: Postgres cancels it after 150ms."""
    sep = "&" if "?" in dsn else "?"
    url = (
        dsn.replace("postgresql://", "postgresql+psycopg://")
        + f"{sep}options=-c%20statement_timeout%3D150"
    )
    _point_database(monkeypatch, url)

    async def slow(conn: Any, *a: Any, **k: Any) -> Any:
        await conn.execute("SELECT pg_sleep(5)")

    monkeypatch.setattr("rag_platform.api.routes.chats.sql_access.get_session", slow)


def test_postgres_statement_timeout_returns_the_envelope_quickly(
    env: Env, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time  # noqa: PLC0415

    _slow_session(monkeypatch, dsn)
    t0 = time.perf_counter()
    with capture_logs() as logs:
        r = env.client.get("/v1/chats/abc", headers=VIEWER)
    assert time.perf_counter() - t0 < 3  # cancelled by Postgres, not waited out
    assert_envelope(r)
    assert any(e.get("error_type") == "QueryCanceled" for e in logs)


def test_postgres_statement_timeout_is_504_dependency_unavailable(
    env: Env, dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _slow_session(monkeypatch, dsn)
    r = env.client.get("/v1/chats/abc", headers=VIEWER)
    assert r.status_code == 504 and r.json()["error"]["code"] == "dependency_unavailable"


def test_failed_chat_request_is_retryable_with_the_same_idempotency_key(env: Env) -> None:
    class Boom:
        async def retrieve(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("down")

    real = env.svc._retriever  # type: ignore[attr-defined]  # noqa: SLF001
    cid, key = env.chat(), {"Idempotency-Key": "chaos-key-0001", **VIEWER}
    env.svc._retriever = Boom()  # type: ignore[attr-defined]  # noqa: SLF001
    first = env.client.post(f"/v1/chats/{cid}/messages", json={"content": Q}, headers=key)
    assert_envelope(first, 500)
    env.svc._retriever = real  # type: ignore[attr-defined]  # noqa: SLF001
    env.script([GOOD])
    again = env.client.post(f"/v1/chats/{cid}/messages", json={"content": Q}, headers=key)
    assert again.status_code == 200 and again.json()["answer_status"] == "answered"
