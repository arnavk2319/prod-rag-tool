"""Migration 0007: nullable chat title with a CHECK; rag_app may update only that column."""

import psycopg
import pytest
from alembic import command
from psycopg import errors
from test_policy_tables import _cfg, dsn

__all__ = ["dsn"]

pytestmark = pytest.mark.integration

COLS = (
    "SELECT column_name, is_nullable, column_default FROM information_schema.columns "
    "WHERE table_name = 'chat_sessions' AND column_name = 'title'"
)
UPDATE_COLS = (
    "SELECT column_name FROM information_schema.column_privileges WHERE grantee = 'rag_app' "
    "AND table_name = 'chat_sessions' AND privilege_type = 'UPDATE' ORDER BY 1"
)
SEED = "INSERT INTO chat_sessions (session_id, tenant_id, user_id) VALUES ('s', 'acme', 'u')"


def _app(d: str) -> psycopg.Connection:
    c = psycopg.connect(d, autocommit=True)
    c.execute("SET ROLE rag_app")
    return c


def test_title_is_nullable_without_default_and_existing_rows_stay_null(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        assert c.execute(COLS).fetchall() == [("title", "YES", None)]  # type: ignore[arg-type]
        c.execute(SEED)  # type: ignore[arg-type]
        assert c.execute("SELECT title FROM chat_sessions").fetchone() == (None,)


@pytest.mark.parametrize("bad", ["", " ", " \t\n ", "x" * 201])
def test_check_refuses_empty_blank_and_too_long(dsn: str, bad: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SEED)  # type: ignore[arg-type]
        with pytest.raises(errors.CheckViolation):
            c.execute("UPDATE chat_sessions SET title = %s", (bad,))


def test_check_allows_bounds(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SEED)  # type: ignore[arg-type]
        for ok in ("x", "x" * 200, None):
            c.execute("UPDATE chat_sessions SET title = %s", (ok,))


def test_rag_app_can_update_only_the_title_column(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SEED)  # type: ignore[arg-type]
        assert [r[0] for r in c.execute(UPDATE_COLS).fetchall()] == ["title"]  # type: ignore[arg-type]
    with _app(dsn) as c:
        c.execute("SELECT set_config('app.tenant_id', 'acme', false)")
        c.execute("UPDATE chat_sessions SET title = 'ok' WHERE session_id = 's'")
        assert c.execute("SELECT title FROM chat_sessions").fetchone() == ("ok",)
    for col in ("tenant_id", "user_id", "session_id", "created_at"):
        with _app(dsn) as c, pytest.raises(errors.InsufficientPrivilege):
            c.execute(f"UPDATE chat_sessions SET {col} = {col}")  # type: ignore[arg-type]  # noqa: S608
    with _app(dsn) as c:  # select and delete are unchanged
        c.execute("SELECT set_config('app.tenant_id', 'acme', false)")
        c.execute("DELETE FROM chat_sessions WHERE session_id = 's'")


def test_upgrade_downgrade_upgrade(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute(SEED)  # type: ignore[arg-type]
        c.execute("UPDATE chat_sessions SET title = 'kept'")
    command.downgrade(_cfg(), "0006")
    with psycopg.connect(dsn, autocommit=True) as c:
        assert c.execute(COLS).fetchall() == []  # type: ignore[arg-type]
        assert c.execute("SELECT version_num FROM alembic_version").fetchone() == ("0006",)
        privs = c.execute(UPDATE_COLS).fetchall()  # type: ignore[arg-type]
        assert {r[0] for r in privs} >= {"tenant_id", "user_id"}  # table-level UPDATE is back
        assert c.execute("SELECT count(*) FROM chat_sessions").fetchone() == (1,)
    command.upgrade(_cfg(), "head")
    with psycopg.connect(dsn, autocommit=True) as c:
        assert c.execute("SELECT title FROM chat_sessions").fetchone() == (None,)
        assert [r[0] for r in c.execute(UPDATE_COLS).fetchall()] == ["title"]  # type: ignore[arg-type]
        with pytest.raises(errors.CheckViolation):
            c.execute("UPDATE chat_sessions SET title = ''")
