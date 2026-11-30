"""DELETE /v1/chats/{id}: owner predicate and role gate without a database."""

from typing import Any

import pytest

from rag_platform.adapters import sql_access
from rag_platform.api.routes import chats
from rag_platform.auth.rbac import ROUTE_ROLES, allows


class _Cur:
    def __init__(self, n: int) -> None:
        self.rowcount = n


class _Conn:
    def __init__(self, n: int) -> None:
        self.n = n
        self.calls: list[tuple[str, Any]] = []

    async def execute(self, sql: str, params: Any) -> _Cur:
        self.calls.append((sql, params))
        return _Cur(self.n)


@pytest.mark.parametrize(("n", "expected"), [(1, True), (0, False)])
async def test_delete_session_is_scoped_to_tenant_and_owner(n: int, expected: bool) -> None:
    conn = _Conn(n)
    assert await sql_access.delete_session(conn, "t1", "u1", "c-1") is expected  # type: ignore[arg-type]
    sql, params = conn.calls[0]
    assert "tenant_id = %s" in sql and "user_id = %s" in sql
    assert params == ("c-1", "t1", "u1")


def test_role_gate_is_any_chat_user_and_viewer_may_delete_own_chat() -> None:
    roles = ROUTE_ROLES["delete_chat"]
    assert roles is not None and allows({"viewer"}, roles)
    assert not allows({"nobody"}, roles)


async def test_handler_logs_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    class _Ctx:
        principal = type("P", (), {"tenant_id": "t1", "user_id": "u1"})()
        conn = type("C", (), {"execute": _Conn(1).execute, "commit": staticmethod(_noop)})()

    out = await chats.delete_chat("c-secret-title", _Ctx())  # type: ignore[arg-type]
    seen = capsys.readouterr()
    assert out.status == "deleted"
    assert seen.out == "" and seen.err == ""


async def _noop() -> None:
    return None
