"""T-027: the audit chain is linear under concurrency, verifiable, and tamper-evident.

Needs TEST_DATABASE_URL (skipped otherwise). The test DSN is the owner, so `verify_chain` can see
every tenant's rows; appends run as `rag_app` like the application.
"""

# ruff: noqa: F811
import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest
from ingest_helpers import q
from test_ingest_pipeline import dsn  # noqa: F401  (fixture)

from rag_platform.adapters import sql_audit, sql_flags
from rag_platform.adapters._pg import tx
from rag_platform.cli.audit import main as audit_cli

pytestmark = pytest.mark.integration


async def _append(dsn: str, tenant: str, n: int) -> None:
    async with tx(dsn, tenant_id=tenant) as c:
        await sql_audit.append(
            c, tenant_id=tenant, actor="u1", action="admin.flag.set", target=f"k{n}",
            detail={"n": n},
        )  # fmt: skip


def _seed(dsn: str, count: int = 5) -> None:
    async def go() -> None:
        for i in range(count):
            await _append(dsn, "bank-a" if i % 2 else "bank-b", i)

    asyncio.run(go())


def test_intact_chain_verifies_and_cli_exits_zero(
    dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed(dsn)
    assert asyncio.run(sql_audit.verify_chain(dsn)) == (5, None)
    monkeypatch.setenv("DATABASE_ADMIN_URL", dsn)
    assert audit_cli(["verify"]) == 0


def test_tampered_row_is_named_and_cli_exits_nonzero(
    dsn: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _seed(dsn)
    ids = [r[0] for r in q(dsn, "SELECT audit_id FROM audit_log ORDER BY audit_id")]
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as c:  # owner can disable the guard trigger
        c.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_no_change")
        c.execute("UPDATE audit_log SET actor = 'mallory' WHERE audit_id = %s", (ids[2],))
        c.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_no_change")
    assert asyncio.run(sql_audit.verify_chain(dsn)) == (5, ids[2])
    monkeypatch.setenv("DATABASE_ADMIN_URL", dsn)
    assert audit_cli(["verify"]) == 1
    assert f"audit_id={ids[2]}" in capsys.readouterr().out


def test_deleted_middle_row_is_detected(dsn: str) -> None:
    _seed(dsn)
    ids = [r[0] for r in q(dsn, "SELECT audit_id FROM audit_log ORDER BY audit_id")]
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("ALTER TABLE audit_log DISABLE TRIGGER audit_log_no_change")
        c.execute("DELETE FROM audit_log WHERE audit_id = %s", (ids[1],))
        c.execute("ALTER TABLE audit_log ENABLE TRIGGER audit_log_no_change")
    assert asyncio.run(sql_audit.verify_chain(dsn)) == (4, ids[2])


def test_twenty_concurrent_appends_keep_one_linear_chain(dsn: str) -> None:
    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [
            pool.submit(asyncio.run, _append(dsn, "bank-a" if i % 2 else "bank-b", i))
            for i in range(20)
        ]
        for f in futures:
            f.result()
    rows = q(dsn, "SELECT prev_hash, hash FROM audit_log ORDER BY audit_id")
    assert len(rows) == 20
    assert rows[0][0] is None
    for earlier, later in zip(rows, rows[1:], strict=False):
        assert later[0] == earlier[1]  # each row points at its predecessor: no fork
    assert len({r[1] for r in rows}) == 20
    assert asyncio.run(sql_audit.verify_chain(dsn)) == (20, None)


def test_tenant_lists_only_its_own_audit_rows(dsn: str) -> None:
    _seed(dsn, 6)

    async def list_for(tenant: str) -> list[dict]:  # type: ignore[type-arg]
        async with tx(dsn, tenant_id=tenant) as c:
            rows, _ = await sql_audit.list_page(c, limit=50, cursor=None)
        return rows

    a, b = asyncio.run(list_for("bank-a")), asyncio.run(list_for("bank-b"))
    assert len(a) == 3 and len(b) == 3
    assert {r["audit_id"] for r in a}.isdisjoint({r["audit_id"] for r in b})


def test_kill_switch_flag_lives_in_postgres(dsn: str) -> None:
    async def go() -> list[bool]:
        seen = []
        async with tx(dsn, tenant_id="bank-a") as c:
            seen.append(await sql_flags.generation_enabled(c))  # no row: enabled
            await sql_flags.put_flag(c, "generation_enabled", False, "u1")
        async with tx(dsn, tenant_id="bank-b") as c:  # another connection and tenant
            seen.append(await sql_flags.generation_enabled(c))
        return seen

    assert asyncio.run(go()) == [True, False]
    assert q(dsn, "SELECT value FROM control_flags WHERE flag = 'generation_enabled'") == [(False,)]


def test_audit_detail_listing_is_tenant_scoped_and_chain_still_verifies(dsn: str) -> None:  # noqa: F811
    """T-050: list_page under tenant A's RLS returns A's detail only; the chain is unchanged."""

    async def go() -> list[dict[str, object]]:
        for t, n in (("bank-a", 1), ("bank-b", 2)):
            await _append(dsn, t, n)
        async with tx(dsn, tenant_id="bank-a") as c:
            rows, _ = await sql_audit.list_page(c, limit=50, cursor=None)
        return rows

    rows = asyncio.run(go())
    assert rows and all(r["detail"] == {"n": 1} for r in rows if r["target"] == "k1")
    assert all(r["target"] != "k2" for r in rows)
    assert asyncio.run(sql_audit.verify_chain(dsn))[1] is None
