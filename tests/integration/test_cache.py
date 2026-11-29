"""T-025 answer cache through the chat route: scoping, versions, never-cached cases, Redis down."""
# ruff: noqa: F811

import json

import pytest
from limits_helpers import DownKV, install
from test_policy_tables import dsn  # noqa: F401
from tests.api.test_chat_db import GOOD, VIEWER, VIEWER2, Env, Q, env  # noqa: F401
from tests.auth_helpers import TENANT_A, TENANT_B, bearer

from rag_platform.services.generation.service import GenerationService

pytestmark = pytest.mark.integration


def test_hit_serves_the_original_model_without_a_model_call(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch)
    env.script([GOOD])
    first = env.ask(env.chat()).json()
    assert first["cache"] == "miss" and first["served_model"] == "a"
    calls = len(env.provider.calls)
    second = env.ask(env.chat(VIEWER2), headers=VIEWER2).json()  # same tenant and roles
    assert second["cache"] == "hit" and second["served_model"] == "a"
    assert second["content"] == first["content"] and second["citations"] == first["citations"]
    assert second["id"] != first["id"] and second["trace_id"] != first["trace_id"]
    assert len(env.provider.calls) == calls  # no model call on a hit
    t = env.client.get("/v1/traces", headers=VIEWER2).json()["items"][0]
    assert t["cache"] == "hit" and t["served_model"] == "a"
    assert env.client.get("/v1/traces", headers=VIEWER).json()["items"][0]["cache"] == "miss"
    stored = env.client.get(f"/v1/chats/{second['chat_id']}", headers=VIEWER2).json()
    assert [m["id"] for m in stored["messages"]] == [second["id"]]  # the exchange is stored


def test_question_is_normalised_for_the_key(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)
    env.script([GOOD])
    env.ask(env.chat())
    again = env.ask(env.chat(), "  HOW much are meals   reimbursed per day?  ").json()
    assert again["cache"] == "hit"


def test_a_different_tenant_never_hits(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)
    env.script([GOOD])
    mine = env.ask(env.chat()).json()
    assert mine["answer_status"] == "answered"
    other = bearer("viewer", TENANT_B)
    calls = len(env.provider.calls)
    theirs = env.ask(env.chat(other), headers=other)
    assert theirs.status_code == 200
    body = theirs.json()
    assert body["cache"] != "hit" and body["content"] != mine["content"]
    assert body["citations"] == [] and len(env.provider.calls) == calls  # abstained on its own data


def test_a_different_role_set_misses(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)
    env.script([GOOD, GOOD])
    env.ask(env.chat())
    analyst = bearer("analyst", TENANT_A)
    r = env.ask(env.chat(analyst), headers=analyst).json()
    assert r["cache"] == "miss"
    again = env.ask(env.chat(analyst), headers=analyst).json()
    assert again["cache"] == "hit"


def test_a_new_prompt_version_misses(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch)
    env.script([GOOD, GOOD])
    env.ask(env.chat())
    monkeypatch.setattr(
        GenerationService, "cache_versions", lambda self: ("prompt-next", "chain-1")
    )
    assert env.ask(env.chat()).json()["cache"] == "miss"
    assert env.ask(env.chat()).json()["cache"] == "hit"


def test_evidence_only_is_never_cached(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)
    env.script([GOOD])
    admin = bearer("admin", TENANT_A)
    env.client.put("/v1/admin/flags/generation_enabled", json={"value": False}, headers=admin)
    off = env.ask(env.chat()).json()
    assert off["answer_status"] == "evidence_only" and off["cache"] == "bypass"
    env.client.put("/v1/admin/flags/generation_enabled", json={"value": True}, headers=admin)
    on = env.ask(env.chat()).json()  # nothing was stored while the switch was off
    assert on["answer_status"] == "answered" and on["cache"] == "miss"
    env.client.put("/v1/admin/flags/generation_enabled", json={"value": False}, headers=admin)
    assert env.ask(env.chat()).json()["cache"] == "bypass"  # no cached model answer while off


def test_follow_up_questions_bypass_the_cache(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install(monkeypatch)
    rewrite = json.dumps({"answer": Q, "claims": [], "abstain": False})
    env.script([GOOD, rewrite, GOOD])
    cid = env.chat()
    env.ask(cid)
    assert env.ask(cid).json()["cache"] == "bypass"


def test_redis_down_means_no_cache_and_no_error(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    down = DownKV()
    install(monkeypatch, primary=down)  # type: ignore[arg-type]
    env.script([GOOD, GOOD])
    a, b = env.ask(env.chat()), env.ask(env.chat())
    assert a.status_code == b.status_code == 200
    assert b.json()["cache"] == "miss" and len(env.provider.calls) >= 2
    assert down.calls >= 1
