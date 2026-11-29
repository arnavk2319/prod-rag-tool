"""ADR-0010: dbadmin re-checks object state itself (it cannot verify the caller's JWT)."""

from types import SimpleNamespace
from typing import Any

import pytest

from rag_platform.domain import privileged_ops as po
from rag_platform.domain.errors import Conflict, NotFound, ValidationFailed
from rag_platform.domain.policy import PolicyStatus
from rag_platform.worker.privileged import OwnerOps, owner_dsn_from_env


def _req(op: str, **kw: Any) -> po.PrivilegedRequest:
    return po.PrivilegedRequest(
        job_id="j", op=op, tenant_id="platform", actor="api", iat=1, exp=2, **kw
    )


def _ops(
    monkeypatch: pytest.MonkeyPatch, status: str = "staged"
) -> tuple[OwnerOps, dict[str, Any]]:
    ops = OwnerOps("postgresql://owner@db/x")
    seen: dict[str, Any] = {}

    async def st(version: str | None) -> str:
        if status == "missing":
            raise NotFound("index version not found")
        return status

    async def unlisted(version: str, tenants: Any) -> tuple[int, int]:
        seen["tenants"] = list(tenants)
        return 3, 4

    async def retain(keep: int) -> list[str]:
        seen["keep"] = keep
        return ["iv-old"]

    async def partition(version: str) -> None:
        seen["partition"] = version

    monkeypatch.setattr(ops, "_status", st)
    monkeypatch.setattr(ops._store, "measure_unlisted", unlisted)
    monkeypatch.setattr(ops._store, "retain", retain)
    monkeypatch.setattr(ops._writer, "ensure_partition", partition)
    return ops, seen


def _policy(monkeypatch: pytest.MonkeyPatch, ops: OwnerOps, status: PolicyStatus) -> None:
    pol = SimpleNamespace(
        status=status, documents=[SimpleNamespace(tenant_id=t) for t in ("b", "a", "b")]
    )

    async def get(version: str) -> Any:
        return pol

    monkeypatch.setattr(ops._policies, "get_for_version", get)


def test_every_allow_listed_op_has_a_handler_and_nothing_else() -> None:
    assert set(OwnerOps("postgresql://owner@db/x").handlers()) == set(po.OPS)


async def test_measure_derives_tenants_from_the_policy_not_the_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops, seen = _ops(monkeypatch)
    _policy(monkeypatch, ops, PolicyStatus.INDEXED)
    out = await ops.measure(_req(po.OP_MEASURE, index_version="iv-1"))
    assert out == {"unlisted_chunk_rows": 3, "unlisted_parent_rows": 4}
    assert seen["tenants"] == ["a", "b"]


async def test_measure_refuses_a_policy_that_is_not_indexed_or_a_missing_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops, _ = _ops(monkeypatch)
    _policy(monkeypatch, ops, PolicyStatus.COMMITTED)
    with pytest.raises(Conflict):
        await ops.measure(_req(po.OP_MEASURE, index_version="iv-1"))
    ops, _ = _ops(monkeypatch, "missing")
    with pytest.raises(NotFound):
        await ops.measure(_req(po.OP_MEASURE, index_version="iv-1"))


@pytest.mark.parametrize("keep", [None, 0, 21, -1])
async def test_retain_bounds_are_rechecked(
    monkeypatch: pytest.MonkeyPatch, keep: int | None
) -> None:
    ops, seen = _ops(monkeypatch)
    with pytest.raises(ValidationFailed):
        await ops.retain(_req(po.OP_RETAIN, keep=keep))
    assert "keep" not in seen


async def test_retain_passes_keep_to_the_store_which_protects_live_and_its_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops, seen = _ops(monkeypatch)
    assert await ops.retain(_req(po.OP_RETAIN, keep=3)) == {"removed": ["iv-old"]}
    assert seen["keep"] == 3  # never-drop-live-or-parent is enforced in SqlIndexVersionStore.retain


@pytest.mark.parametrize("status", ["committed", "rolled_back", "rejected", "failed"])
async def test_partition_only_for_a_version_being_staged(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    ops, seen = _ops(monkeypatch, status)
    with pytest.raises(Conflict):
        await ops.partition(_req(po.OP_PARTITION, index_version="iv-1"))
    assert "partition" not in seen


@pytest.mark.parametrize("status", ["building", "staged"])
async def test_partition_creates_for_a_staged_version(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    ops, seen = _ops(monkeypatch, status)
    await ops.partition(_req(po.OP_PARTITION, index_version="iv-1"))
    assert seen["partition"] == "iv-1"


def test_owner_dsn_comes_from_the_file_secret_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    monkeypatch.delenv("DATABASE_ADMIN_URL_FILE", raising=False)
    monkeypatch.setenv("DATABASE_ADMIN_URL", "postgresql://owner:pw@db/x")  # ignored by design
    with pytest.raises(RuntimeError, match="DATABASE_ADMIN_URL_FILE"):
        owner_dsn_from_env()
    f = tmp_path / "dsn"
    f.write_text("postgresql://owner:pw@db/x\n")
    monkeypatch.setenv("DATABASE_ADMIN_URL_FILE", str(f))
    assert owner_dsn_from_env() == "postgresql://owner:pw@db/x"
    f.write_text("")
    with pytest.raises(RuntimeError, match="empty"):
        owner_dsn_from_env()


def test_owner_dsn_gets_statement_and_lock_timeouts_without_losing_its_query() -> None:
    from urllib.parse import unquote

    from rag_platform.worker.privileged import with_timeouts

    out = unquote(
        with_timeouts("postgresql+psycopg://o:pw@db:5432/ragapp?sslmode=disable", 15000, 5000)
    )
    assert "sslmode=disable" in out
    assert "statement_timeout=15000" in out and "lock_timeout=5000" in out
    twice = unquote(
        with_timeouts(out, 1000, 100)
    )  # an existing options value is replaced, not stacked
    assert twice.count("statement_timeout") == 1 and "statement_timeout=1000" in twice
