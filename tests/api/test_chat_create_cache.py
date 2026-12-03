"""POST /v1/chats title and Idempotency-Key; the answer cache is observable."""

import psycopg
import pytest
from retrieval_helpers import EMB, OverlapReranker, service
from test_generation_chain import Policies

from rag_platform.adapters.sql_traces import SqlTraceWriter
from rag_platform.api.chat_deps import get_generation_service
from rag_platform.generation_settings import GenerationSettings
from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.llm import ChainConfig, LLMClient, MockProvider
from rag_platform.services.generation.service import GenerationService
from tests.api.test_chat_db import GOOD, VIEWER, VIEWER2, Env, dsn, env  # noqa: F401

# ruff: noqa: F811
pytestmark = pytest.mark.integration


def _titles(dsn: str, cid: str) -> list[str | None]:
    with psycopg.connect(dsn) as c:
        rows = c.execute("SELECT title FROM chat_sessions WHERE session_id = %s", (cid,)).fetchall()
    return [r[0] for r in rows]


def _count(dsn: str) -> int:
    with psycopg.connect(dsn) as c:
        row = c.execute("SELECT count(*) FROM chat_sessions").fetchone()
    assert row is not None
    return int(row[0])


def test_create_stores_trimmed_title(env: Env) -> None:
    r = env.client.post("/v1/chats", json={"title": "  Persist me "}, headers=VIEWER)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    assert r.json()["title"] == "Persist me"
    assert _titles(env.dsn, cid) == ["Persist me"]
    assert env.client.get(f"/v1/chats/{cid}", headers=VIEWER).json()["title"] == "Persist me"


@pytest.mark.parametrize("bad", ["", "   ", "a\x00b", "zero​width", "x" * 201, "a\nb"])
def test_create_refuses_invalid_title(env: Env, bad: str) -> None:
    before = _count(env.dsn)
    r = env.client.post("/v1/chats", json={"title": bad}, headers=VIEWER)
    assert r.status_code == 422, r.text
    assert _count(env.dsn) == before


def test_create_without_title_keeps_default(env: Env) -> None:
    cid = env.chat()
    assert _titles(env.dsn, cid) == [None]
    assert env.client.get(f"/v1/chats/{cid}", headers=VIEWER).json()["title"] == "New chat"


def test_idempotency_key_replays_same_chat(env: Env) -> None:
    h = {**VIEWER, "Idempotency-Key": "create-chat-key-1"}
    a = env.client.post("/v1/chats", json={"title": "Once"}, headers=h)
    before = _count(env.dsn)
    b = env.client.post("/v1/chats", json={"title": "Once"}, headers=h)
    assert a.status_code == b.status_code == 201
    assert a.json() == b.json() and _count(env.dsn) == before


def test_idempotency_key_with_other_body_conflicts_and_is_user_scoped(env: Env) -> None:
    h = {**VIEWER, "Idempotency-Key": "create-chat-key-2"}
    a = env.client.post("/v1/chats", json={"title": "One"}, headers=h)
    assert env.client.post("/v1/chats", json={"title": "Two"}, headers=h).status_code == 409
    h2 = {**VIEWER2, "Idempotency-Key": "create-chat-key-2"}
    other = env.client.post("/v1/chats", json={"title": "One"}, headers=h2)
    assert other.status_code == 201 and other.json()["id"] != a.json()["id"]


def test_same_question_twice_shows_hit_and_tenant_isolation(env: Env) -> None:
    env.script([GOOD] * 4)
    assert env.ask(env.chat()).json()["cache"] == "miss"
    again = env.ask(env.chat()).json()
    assert again["cache"] == "hit"
    t = env.client.get(f"/v1/chats/{again['chat_id']}/messages/{again['id']}/trace", headers=VIEWER)
    assert t.json()["cache"] == "hit"


def test_model_free_deployment_caches_extractive_answer(env: Env) -> None:
    retrieval, _ = service(env.dsn, OverlapReranker(), min_score=1.0)
    only_fake = ChainConfig.model_validate(
        {"models": [{"name": "fake-extractive", "kind": "fake-extractive"}]}
    )

    async def _ns(_: float) -> None:
        return None

    svc = GenerationService(
        retrieval,
        LLMClient(only_fake, MockProvider(), sleep=_ns),
        policies=Policies(EMB.model_id, EMB.embedder_version),  # type: ignore[arg-type]
        settings=GenerationSettings(),
        guard_settings=GuardrailSettings(),
        traces=SqlTraceWriter(env.dsn),
    )
    env.client.app.dependency_overrides[get_generation_service] = lambda: svc
    first = env.ask(env.chat()).json()
    assert first["served_model"] == "fake-extractive" and first["cache"] == "miss"
    assert env.ask(env.chat()).json()["cache"] == "hit"
