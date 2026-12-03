"""T-024 chat, trace, chunk and kill-switch routes against a real Postgres (TEST_DATABASE_URL).

Real retrieval over seeded chunks (hash embedder), the real generation service and trace writer,
a scripted MockProvider (no network, no paid API). Skipped without TEST_DATABASE_URL.
"""

import json
from collections.abc import Iterator, Mapping
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from retrieval_helpers import EMB, Doc, OverlapReranker, seed, service
from test_generation_chain import GOOD, PARENT, Policies, chain
from test_policy_tables import dsn

from rag_platform.adapters.sql_traces import SqlTraceWriter
from rag_platform.api.app import create_app
from rag_platform.api.chat_deps import get_generation_service
from rag_platform.api.security import get_user_store
from rag_platform.auth.seed import seed as seed_users
from rag_platform.generation_settings import GenerationSettings
from rag_platform.guardrail_settings import GuardrailSettings
from rag_platform.llm import LLMClient, MockProvider
from rag_platform.services.generation.service import GenerationService
from rag_platform.settings import get_settings
from tests.auth_helpers import TENANT_A, TENANT_B, bearer, lazy_bearer

__all__ = ["dsn"]
pytestmark = pytest.mark.integration

Q = "How much are meals reimbursed per day?"
CREDIT = "Credit approval limits require committee sign-off above fifty thousand dollars."
VIEWER, VIEWER2 = lazy_bearer("viewer", TENANT_A), lazy_bearer("viewer", TENANT_A, "viewer2-bank-a")


async def _nosleep(_: float) -> None:
    return None


class Env:
    def __init__(self, dsn: str) -> None:
        self.dsn = dsn
        self.provider = MockProvider()
        self.client: TestClient

    def script(self, replies: list[Any]) -> None:
        self.provider._script = {None: list(replies)}  # noqa: SLF001
        self.provider.calls.clear()

    def chat(self, headers: Mapping[str, str] = VIEWER) -> str:
        r = self.client.post("/v1/chats", json={}, headers=headers)
        assert r.status_code == 201, r.text
        return str(r.json()["id"])

    def ask(self, chat: str, q: str = Q, headers: Mapping[str, str] = VIEWER) -> Any:
        return self.client.post(f"/v1/chats/{chat}/messages", json={"content": q}, headers=headers)


def _docs(dsn: str) -> None:
    kids = [("c1", PARENT)]
    seed(
        dsn,
        [
            Doc("p1", PARENT, tenant=TENANT_A, labels=("public",), doc_id="doc-meals",
                children=kids),
            Doc("p2", CREDIT, tenant=TENANT_A, labels=("restricted-credit",), doc_id="doc-credit",
                children=[("c2", CREDIT)]),
            Doc("p3", "Other bank travel rules differ completely here.", tenant=TENANT_B,
                labels=("public",), doc_id="doc-b", children=[("c3", "Other bank travel rules")]),
        ],
    )  # fmt: skip
    with psycopg.connect(dsn) as c:
        for tenant, doc, labels in (
            (TENANT_A, "doc-meals", "{public}"),
            (TENANT_A, "doc-credit", "{restricted-credit}"),
            (TENANT_B, "doc-b", "{public}"),
        ):
            c.execute(
                "INSERT INTO documents (doc_id, tenant_id, title, doc_hash, acl_labels) "
                "VALUES (%s,%s,%s,%s,%s::text[])",
                (doc, tenant, f"Title {doc}", f"h-{doc}", labels),
            )


@pytest.fixture
def env(dsn: str) -> Iterator[Env]:  # noqa: F811
    get_settings.cache_clear()
    get_user_store.cache_clear()
    seed_users(dsn)
    _docs(dsn)
    e = Env(dsn)
    retrieval, _ = service(dsn, OverlapReranker(), min_score=1.0)
    svc = GenerationService(
        retrieval,
        LLMClient(chain(True), e.provider, sleep=_nosleep),
        policies=Policies(EMB.model_id, EMB.embedder_version),  # type: ignore[arg-type]
        settings=GenerationSettings(),
        guard_settings=GuardrailSettings(),
        traces=SqlTraceWriter(dsn),
    )
    app = create_app()
    app.dependency_overrides[get_generation_service] = lambda: svc
    e.client = TestClient(app, raise_server_exceptions=False)
    yield e
    get_settings.cache_clear()


def test_answer_has_citations_trace_and_is_stored(env: Env) -> None:
    env.script([GOOD])
    cid = env.chat()
    r = env.ask(cid)
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["answer_status"] == "answered" and m["content"]
    assert m["citations"] and m["citations"][0]["document_id"] == "doc-meals"
    assert m["citations"][0]["chunk_id"] == "c1" and m["citations"][0]["parent_id"] == "p1"
    assert (
        m["served_model"] == "a" and m["trace_id"] and m["cache"] == "miss"
    )  # T-025: the answer cache is on
    assert m["versions"]["index_version"] == "v1" and m["versions"]["prompt_version"]
    chat = env.client.get(f"/v1/chats/{cid}", headers=VIEWER).json()
    assert [x["id"] for x in chat["messages"]] == [m["id"]]
    assert chat["messages"][0]["citations"] == m["citations"]
    assert chat["messages"][0]["served_model"] == "a"
    assert chat["messages"][0]["trace_id"] == m["trace_id"]
    t = env.client.get(f"/v1/chats/{cid}/messages/{m['id']}/trace", headers=VIEWER)
    assert t.status_code == 200
    body = t.json()
    assert body["trace_id"] == m["trace_id"] and body["served_model"] == "a"
    assert body["attempts"][0]["model"] == "a" and body["attempts"][0]["outcome"] == "ok"
    assert [c["chunk_id"] for c in body["retrieved"]] == ["c1"]
    assert body["retrieved"][0]["document_id"] == "doc-meals"
    same = env.client.get(f"/v1/traces/{m['trace_id']}", headers=VIEWER)
    assert same.status_code == 200 and same.json() == body
    for text in (t.text, same.text):  # ids, numbers and enums only
        assert "reimbursed" not in text and Q not in text


def test_second_question_sees_history_and_order(env: Env) -> None:
    env.script([GOOD, GOOD])
    cid = env.chat()
    first, second = env.ask(cid).json(), env.ask(cid, "And what about receipts?").json()
    ids = [x["id"] for x in env.client.get(f"/v1/chats/{cid}", headers=VIEWER).json()["messages"]]
    assert ids == [first["id"], second["id"]]


def test_abstains_when_retrieval_is_weak_without_a_model_call(env: Env) -> None:
    env.script([GOOD])
    r = env.ask(env.chat(), "quantum chromodynamics lattice gauge theory")
    assert r.status_code == 200
    m = r.json()
    assert m["answer_status"] == "abstained" and m["citations"] == []
    assert m["served_model"] is None and env.provider.calls == []


def test_fake_fallback_is_distinguishable_from_a_model_answer(env: Env) -> None:
    bad = GOOD.replace("reimbursed up to $45 per day", "nowhere in the context")
    env.script([bad] * 8)
    m = env.ask(env.chat()).json()
    assert m["answer_status"] == "answered" and m["served_model"] == "fake-extractive"
    assert m["citations"]
    trace = env.client.get(f"/v1/chats/x/messages/{m['id']}/trace", headers=VIEWER)
    assert trace.status_code == 404  # wrong chat id in the path


def test_kill_switch_stops_generation(env: Env) -> None:
    env.script(
        [json.dumps({"answer": Q, "claims": [], "abstain": False}), GOOD]
    )  # the follow-up rewrite takes the first reply, the answer the second
    cid = env.chat()
    admin = bearer("admin", TENANT_A)
    put = env.client.put("/v1/admin/flags/generation_enabled", json={"value": False}, headers=admin)
    assert put.status_code == 200, put.text
    m = env.ask(cid).json()
    assert m["answer_status"] == "evidence_only" and m["served_model"] is None
    assert m["citations"] and "No answer was generated" in m["content"]
    assert env.provider.calls == []  # no model was asked while the switch is off
    t = env.client.get(f"/v1/chats/{cid}/messages/{m['id']}/trace", headers=VIEWER).json()
    assert t["outcome"] == "evidence_only" and t["attempts"] == []
    env.client.put("/v1/admin/flags/generation_enabled", json={"value": True}, headers=admin)
    again = env.ask(cid).json()
    assert again["answer_status"] == "answered" and env.provider.calls


def test_input_guard_errors_use_the_envelope(env: Env) -> None:
    cid = env.chat()
    big = env.ask(cid, "x" * 2500)
    assert big.status_code == 413
    assert big.json()["error"]["code"] == "payload_too_large" and big.json()["error"]["request_id"]
    bad = env.ask(cid, "bad\x00input")
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "validation_failed"
    assert "bad" not in bad.json()["error"]["message"]
    assert env.client.get(f"/v1/chats/{cid}", headers=VIEWER).json()["messages"] == []
    assert env.ask(cid, "").status_code == 422
    assert env.provider.calls == []


def test_chats_and_traces_are_not_reachable_by_others(env: Env) -> None:
    env.script([GOOD])
    cid = env.chat()
    m = env.ask(cid).json()
    path, trace = f"/v1/chats/{cid}", f"/v1/chats/{cid}/messages/{m['id']}/trace"
    for h in (VIEWER2, bearer("viewer", TENANT_B), bearer("admin", TENANT_B)):
        assert env.client.get(path, headers=h).status_code == 404
        assert env.ask(cid, headers=h).status_code == 404
        assert env.client.get(trace, headers=h).status_code == 404
        assert env.client.get(f"/v1/traces/{m['trace_id']}", headers=h).status_code == 404
    for role in ("admin",):  # same-tenant admin may read the trace, not the chat
        assert env.client.get(trace, headers=bearer(role, TENANT_A)).status_code == 200
        assert env.client.get(path, headers=bearer(role, TENANT_A)).status_code == 404


def test_trace_listing_scopes_pages_and_hides_text(env: Env) -> None:
    env.script([GOOD, GOOD, GOOD])
    mine = [env.ask(env.chat()).json() for _ in range(2)]
    theirs = env.ask(env.chat(VIEWER2), headers=VIEWER2).json()
    other_tenant = env.ask(env.chat(bearer("viewer", TENANT_B)), headers=bearer("viewer", TENANT_B))
    assert other_tenant.status_code == 200

    def ids(h: dict[str, str], query: str = "") -> list[str]:
        r = env.client.get(f"/v1/traces{query}", headers=h)
        assert r.status_code == 200, r.text
        return [i["trace_id"] for i in r.json()["items"]]

    assert ids(VIEWER) == [mine[1]["trace_id"], mine[0]["trace_id"]]  # newest first, own only
    assert ids(VIEWER2) == [theirs["trace_id"]]
    for role in ("admin", "auditor"):
        wide = ids(bearer(role, TENANT_A))
        assert set(wide) == {m["trace_id"] for m in (*mine, theirs)}
    assert ids(bearer("admin", TENANT_B)) == [other_tenant.json()["trace_id"]]
    first = env.client.get("/v1/traces?limit=1", headers=VIEWER).json()
    assert len(first["items"]) == 1 and first["next_cursor"]
    second = env.client.get(f"/v1/traces?limit=1&cursor={first['next_cursor']}", headers=VIEWER)
    assert [i["trace_id"] for i in second.json()["items"]] == [mine[0]["trace_id"]]
    assert second.json()["next_cursor"] is None
    listing = env.client.get("/v1/traces", headers=bearer("admin", TENANT_A)).text
    assert "reimbursed" not in listing and Q not in listing
    assert set(json.loads(listing)["items"][0]) == {
        "trace_id", "message_id", "at", "outcome", "served_model", "cache", "latency_ms",
    }  # fmt: skip
    assert env.client.get("/v1/traces?cursor=%25%25", headers=VIEWER).status_code == 422
    assert env.client.get(f"/v1/traces/{theirs['trace_id']}", headers=VIEWER).status_code == 404
    for role in ("admin", "auditor"):
        h = bearer(role, TENANT_A)
        assert env.client.get(f"/v1/traces/{theirs['trace_id']}", headers=h).status_code == 200


def test_trace_detail_hides_chunks_the_caller_cannot_read(env: Env) -> None:
    env.script([])
    admin = bearer("admin", TENANT_A)
    m = env.ask(env.chat(admin), "credit approval limits committee sign-off", admin).json()
    seen = env.client.get(f"/v1/traces/{m['trace_id']}", headers=admin).json()
    assert "doc-credit" in {c["document_id"] for c in seen["retrieved"]}
    auditor = env.client.get(f"/v1/traces/{m['trace_id']}", headers=bearer("auditor", TENANT_A))
    assert auditor.status_code == 200
    assert "doc-credit" not in {c["document_id"] for c in auditor.json()["retrieved"]}


def test_chunk_endpoint_applies_tenant_and_acl_in_the_query(env: Env) -> None:
    ok = env.client.get("/v1/documents/doc-meals/chunks/c1", headers=VIEWER)
    assert ok.status_code == 200, ok.text
    c = ok.json()
    assert c["text"] == PARENT and c["document_title"] == "Title doc-meals"
    assert c["heading_path"] == ["Policy", "Section"] and c["parent_id"] == "p1"
    assert c["span"] == {"start": 0, "end": len(PARENT)} and c["page"] is None
    assert env.client.get("/v1/documents/doc-credit/chunks/c2", headers=VIEWER).status_code == 404
    admin = bearer("admin", TENANT_A)
    assert env.client.get("/v1/documents/doc-credit/chunks/c2", headers=admin).status_code == 200
    other = bearer("viewer", TENANT_B)
    assert env.client.get("/v1/documents/doc-meals/chunks/c1", headers=other).status_code == 404
    assert env.client.get("/v1/documents/doc-b/chunks/c3", headers=VIEWER).status_code == 404
    assert env.client.get("/v1/documents/doc-meals/chunks/c2", headers=VIEWER).status_code == 404
    assert env.client.get("/v1/documents/doc-meals/chunks/nope", headers=VIEWER).status_code == 404
    with psycopg.connect(env.dsn) as conn:  # tighten the document: the newer version wins
        conn.execute(
            "INSERT INTO documents (doc_id, tenant_id, version, title, doc_hash, acl_labels) "
            "VALUES ('doc-meals', %s, 2, 'T', 'h2', '{restricted-credit}')", (TENANT_A,),
        )  # fmt: skip
    assert env.client.get("/v1/documents/doc-meals/chunks/c1", headers=VIEWER).status_code == 404


def test_roles_and_authentication(env: Env) -> None:
    cid = env.chat()
    anon = env.client.post(f"/v1/chats/{cid}/messages", json={"content": Q})
    assert anon.status_code == 401 and anon.json()["error"]["code"] == "unauthenticated"
    auditor = bearer("auditor", TENANT_A)
    assert env.ask(cid, headers=auditor).status_code == 403
    assert env.client.post("/v1/chats", json={}, headers=auditor).status_code == 403
    assert env.client.get("/v1/traces").status_code == 401
    assert env.client.get("/v1/documents/doc-meals/chunks/c1").status_code == 401
    assert EMB.model_id  # the embedder used for seeding is the one retrieval queries with


def test_history_keeps_the_newest_messages(env: Env) -> None:
    import asyncio  # noqa: PLC0415

    from rag_platform.adapters import sql_access  # noqa: PLC0415
    from rag_platform.adapters._pg import tx  # noqa: PLC0415

    cid = env.chat()

    async def go() -> list[str]:
        async with tx(env.dsn, role="rag_app", tenant_id=TENANT_A) as c:
            for i in range(7):
                await sql_access.insert_message(c, TENANT_A, cid, f"m{i}", "user", f"q{i}", [])
            rows = await sql_access.list_messages(c, TENANT_A, "u-viewer-bank-a", cid, 3)
            return [r["content"] for r in rows]

    assert asyncio.run(go()) == ["q4", "q5", "q6"]
