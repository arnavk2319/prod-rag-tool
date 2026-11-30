from contextlib import AsyncExitStack
from typing import Any

import pytest

from rag_platform.api.security import TenantContext
from rag_platform.auth.tokens import Principal

P = Principal("u", "t1", frozenset({"viewer"}))


async def test_released_context_does_not_expose_the_returned_connection() -> None:
    closed: list[bool] = []
    stack = AsyncExitStack()
    stack.push_async_callback(lambda: _record(closed))
    conn: Any = object()
    ctx = TenantContext(conn, P, frozenset(), stack)
    assert ctx.held and ctx.conn is conn
    await ctx.release()
    assert closed == [True] and not ctx.held
    with pytest.raises(RuntimeError, match="released"):
        _ = ctx.conn
    await ctx.release()  # idempotent
    assert closed == [True]


async def _record(out: list[bool]) -> None:
    out.append(True)


def test_principal_cannot_be_reassigned() -> None:
    ctx = TenantContext(object(), P, frozenset())  # type: ignore[arg-type]
    with pytest.raises(AttributeError):
        ctx.principal = Principal("x", "t2", frozenset())  # type: ignore[misc]
    assert ctx.principal is P


async def test_context_without_a_stack_keeps_its_connection() -> None:
    conn: Any = object()
    ctx = TenantContext(conn, P, frozenset())  # fakes in API tests: nothing to release
    await ctx.release()
    assert ctx.conn is conn
