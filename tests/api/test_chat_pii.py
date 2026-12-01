"""T-053 (ADR-0013): chat_messages never holds raw SSN or card numbers (names contain chat_pii).

The DB tests need TEST_DATABASE_URL and reuse the scripted-provider environment of test_chat_db
(no network, no paid API). The unit tests run anywhere.
"""

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from rag_platform.chat_pii_settings import get_chat_pii_settings
from rag_platform.jobs import chat_retention
from rag_platform.services.answer_cache import cache_key
from rag_platform.services.chat_pii import redact_counts, redacted_normalised
from rag_platform.services.ingest.reasons import MAX_TEXT_CHARS
from tests.api.test_chat_db import GOOD, VIEWER, Env, Q, dsn, env  # noqa: F401

# ruff: noqa: F811
SSN, CARD = "123-45-6789", "4111 1111 1111 1111"
PII_Q = f"{Q} My SSN is {SSN} and my card is {CARD}."


def test_chat_pii_redact_counts_typed_placeholders() -> None:
    text, counts = redact_counts(PII_Q)
    assert SSN not in text and "4111" not in text
    assert "[SIN]" in text and "[CARD]" in text
    assert counts["[SIN]"] == 1 and counts["[CARD]"] == 1


def test_chat_pii_clean_text_is_stored_unchanged() -> None:
    assert redact_counts(Q) == (Q, {})


def test_chat_pii_oversize_fails_closed() -> None:
    text, counts = redact_counts("x" * (MAX_TEXT_CHARS + 1))
    assert text.startswith("[REDACTED") and counts


def test_chat_pii_cache_key_uses_redacted_text() -> None:
    a = cache_key("t", ["r"], ["l"], "i", "p", "c", redacted_normalised(Q + " ssn 123-45-6789"))
    b = cache_key("t", ["r"], ["l"], "i", "p", "c", redacted_normalised(Q + " ssn 987-65-4321"))
    assert a == b


def test_chat_pii_flag_defaults() -> None:
    s = get_chat_pii_settings()
    assert s.chat_redact_before_store is True and s.chat_retention_days == 30


def _contents(url: str) -> list[str]:
    with psycopg.connect(url) as c:
        return [r[0] for r in c.execute("SELECT content FROM chat_messages").fetchall()]


@pytest.mark.integration
def test_chat_pii_stored_rows_hold_no_ssn_or_card(env: Env) -> None:
    env.script([GOOD])
    cid = env.chat()
    assert env.ask(cid, PII_Q).status_code == 200
    blob = json.dumps(_contents(env.dsn))
    assert SSN not in blob and "4111" not in blob
    assert "[SIN]" in blob and "[CARD]" in blob


@pytest.mark.integration
def test_chat_pii_answer_and_citations_match_flag_off(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.script([GOOD])
    on = env.ask(env.chat(), PII_Q).json()
    monkeypatch.setenv("CHAT_REDACT_BEFORE_STORE", "false")
    get_chat_pii_settings.cache_clear()
    try:
        env.script([GOOD])
        off = env.ask(env.chat(), PII_Q).json()
    finally:
        monkeypatch.delenv("CHAT_REDACT_BEFORE_STORE")
        get_chat_pii_settings.cache_clear()
    assert on["content"] == off["content"] and on["citations"] == off["citations"]
    assert on["answer_status"] == off["answer_status"]


@pytest.mark.integration
def test_chat_pii_logs_hold_no_raw_pii(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    env.script([GOOD])
    with caplog.at_level(logging.DEBUG):
        env.ask(env.chat(), PII_Q)
    assert SSN not in caplog.text and "4111" not in caplog.text


@pytest.mark.integration
def test_chat_pii_other_tenant_cannot_read_messages(env: Env) -> None:
    from tests.api.test_chat_db import TENANT_B  # noqa: PLC0415
    from tests.auth_helpers import bearer  # noqa: PLC0415

    env.script([GOOD])
    cid = env.chat()
    env.ask(cid, PII_Q)
    other = bearer("viewer", TENANT_B)
    assert env.client.get(f"/v1/chats/{cid}", headers=other).status_code == 404


@pytest.mark.integration
def test_chat_pii_retention_deletes_old_and_is_idempotent(env: Env) -> None:
    env.script([GOOD])
    old, new = env.chat(), env.chat()
    env.ask(old, Q)
    env.ask(new, Q)
    stale = datetime.now(UTC) - timedelta(days=45)
    with psycopg.connect(env.dsn) as c:
        c.execute("UPDATE chat_messages SET created_at = %s WHERE session_id = %s", (stale, old))
        c.execute("UPDATE chat_sessions SET created_at = %s WHERE session_id = %s", (stale, old))
    first = asyncio.run(chat_retention.run_retention(env.dsn, 30))
    assert first["messages_deleted"] == 2 and first["sessions_deleted"] == 1
    assert asyncio.run(chat_retention.run_retention(env.dsn, 30)) == {
        "messages_deleted": 0,
        "sessions_deleted": 0,
    }
    with psycopg.connect(env.dsn) as c:
        left = c.execute("SELECT DISTINCT session_id FROM chat_messages").fetchall()
        audits = c.execute(
            "SELECT count(*) FROM audit_log WHERE action = 'chat.retention'"
        ).fetchone()
    assert left == [(new,)]
    assert audits == (2,)


@pytest.mark.integration
def test_chat_pii_backfill_redacts_and_is_idempotent(env: Env) -> None:
    env.script([GOOD])
    cid = env.chat()
    env.ask(cid, Q)
    with psycopg.connect(env.dsn) as c:
        c.execute(
            "UPDATE chat_messages SET content = %s WHERE role = 'user' AND session_id = %s",
            (PII_Q, cid),
        )
    assert asyncio.run(chat_retention.run_backfill(env.dsn, batch=1))["redacted"] == 1
    blob = json.dumps(_contents(env.dsn))
    assert SSN not in blob and "4111" not in blob
    assert asyncio.run(chat_retention.run_backfill(env.dsn))["redacted"] == 0
