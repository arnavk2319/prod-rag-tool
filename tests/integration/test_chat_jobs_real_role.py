"""Chat retention and backfill jobs as a non-superuser table owner (real LOGIN role).

The jobs span tenants with no tenant GUC, so they only work because the owner is exempt from RLS
(RLS is enabled, not FORCEd, on the chat tables). A superuser would pass regardless; this test
uses a NOSUPERUSER NOBYPASSRLS owner and asserts rows are really processed. Skipped without
TEST_DATABASE_URL.
"""

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from test_policy_tables import dsn

from rag_platform.jobs import chat_retention

__all__ = ["dsn"]

pytestmark = pytest.mark.integration
PW = "t065-probe-pw"
SSN = "123-45-6789"
TABLES = ("chat_sessions", "chat_messages")

SETUP = """
DO $$ DECLARE r record; BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 't065_owner') THEN
    CREATE ROLE t065_owner LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD 't065-probe-pw';
  END IF;
  ALTER SCHEMA public OWNER TO t065_owner;
  FOR r IN SELECT oid::regclass AS n FROM pg_class
           WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p') LOOP
    EXECUTE format('ALTER TABLE %s OWNER TO t065_owner', r.n);
  END LOOP;
  ALTER FUNCTION public.audit_append(timestamptz, text, text, text, text, jsonb)
    OWNER TO t065_owner;
  ALTER FUNCTION public.audit_log_append_only() OWNER TO t065_owner;
END $$
"""


@pytest.fixture
def owner_dsn(dsn: str) -> Iterator[str]:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SETUP)  # type: ignore[arg-type]
    yield make_conninfo(dsn, user="t065_owner", password=PW)


def _seed(d: str) -> None:
    """Two tenants, each: one stale session with one stale PII message."""
    stale = datetime.now(UTC) - timedelta(days=90)
    with psycopg.connect(d) as c:
        for t in ("ta", "tb"):
            c.execute(
                "INSERT INTO chat_sessions (session_id, tenant_id, user_id, created_at) "
                "VALUES (%s, %s, 'u', %s)",
                (f"s-{t}", t, stale),
            )
            c.execute(
                "INSERT INTO chat_messages (message_id, session_id, tenant_id, role, content, "
                "created_at) VALUES (%s, %s, %s, 'user', %s, %s)",
                (f"m-{t}", f"s-{t}", t, f"my ssn is {SSN}", stale),
            )


def _count(d: str, table: str) -> int:
    with psycopg.connect(d) as c:
        row = c.execute(f"SELECT count(*) FROM {table}").fetchone()  # type: ignore[arg-type]  # noqa: S608
    assert row is not None
    return int(row[0])


def _force(d: str, on: bool) -> None:
    verb = "FORCE" if on else "NO FORCE"
    with psycopg.connect(d, autocommit=True) as c:
        for t in TABLES:
            c.execute(f"ALTER TABLE {t} {verb} ROW LEVEL SECURITY")  # type: ignore[arg-type]  # noqa: S608


def test_chat_jobs_real_role_owner_is_not_privileged_and_rls_not_forced(
    owner_dsn: str,
) -> None:
    with psycopg.connect(owner_dsn) as c:
        assert c.execute(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ).fetchone() == (False, False)
        rows = c.execute(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class "
            "WHERE relname = ANY(%s) ORDER BY relname",
            (list(TABLES),),
        ).fetchall()
    # pre-check: the jobs rely on the owner bypass, so RLS must be on and not forced
    assert rows == [("chat_messages", True, False), ("chat_sessions", True, False)]


def test_chat_jobs_real_role_backfill_redacts_rows(owner_dsn: str) -> None:
    _seed(owner_dsn)
    out = asyncio.run(chat_retention.run_backfill(owner_dsn))
    assert out["scanned"] == 2 and out["redacted"] == 2
    with psycopg.connect(owner_dsn) as c:
        blobs = [r[0] for r in c.execute("SELECT content FROM chat_messages").fetchall()]
        audits = c.execute("SELECT count(*) FROM audit_log WHERE action = 'chat.backfill'")
        assert audits.fetchone() == (1,)
    assert all(SSN not in b for b in blobs)
    assert asyncio.run(chat_retention.run_backfill(owner_dsn))["redacted"] == 0


def test_chat_jobs_real_role_retention_deletes_across_tenants(owner_dsn: str) -> None:
    _seed(owner_dsn)
    out = asyncio.run(chat_retention.run_retention(owner_dsn, 30))
    assert out == {"messages_deleted": 2, "sessions_deleted": 2}
    assert _count(owner_dsn, "chat_messages") == 0 and _count(owner_dsn, "chat_sessions") == 0
    with psycopg.connect(owner_dsn) as c:
        assert c.execute(
            "SELECT count(*) FROM audit_log WHERE action = 'chat.retention'"
        ).fetchone() == (1,)


def test_chat_jobs_real_role_force_rls_makes_jobs_process_nothing(dsn: str, owner_dsn: str) -> None:
    """Negative check: with FORCE ROW LEVEL SECURITY the owner is filtered and the jobs go blind."""
    _seed(owner_dsn)
    _force(owner_dsn, True)
    try:
        assert asyncio.run(chat_retention.run_backfill(owner_dsn))["scanned"] == 0
        assert asyncio.run(chat_retention.run_retention(owner_dsn, 30)) == {
            "messages_deleted": 0,
            "sessions_deleted": 0,
        }
    finally:
        _force(owner_dsn, False)
    assert asyncio.run(chat_retention.run_backfill(owner_dsn))["scanned"] == 2
