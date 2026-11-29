"""Index-version store for processes without the owner credential (ADR-0010).

Per-tenant gate reads, the alias swap and gate_runs stay on the app role. The two owner-only
steps (cross-tenant gate count, partition removal) go to the `dbadmin` service over RPC.
"""

from collections.abc import Iterable
from contextlib import AbstractAsyncContextManager
from typing import Any

from rag_platform.adapters.redis_privileged_rpc import PrivilegedClient
from rag_platform.adapters.sql_index_versions import Conn, SqlIndexVersionStore
from rag_platform.domain.privileged_ops import OP_MEASURE, OP_RETAIN
from rag_platform.services.index_versions import GateMeasures


class RpcIndexVersionStore:
    def __init__(self, inner: SqlIndexVersionStore, rpc: PrivilegedClient) -> None:
        self._inner = inner
        self._rpc = rpc

    async def measure(
        self, index_version: str, tenants: Iterable[str], *, dim: int, sample: int
    ) -> GateMeasures:
        # dbadmin derives the tenant set from the version's policy; `tenants` is not sent
        m = await self._inner.measure_tenants(index_version, tenants, dim=dim, sample=sample)
        out = await self._rpc.call(OP_MEASURE, index_version=index_version)
        m.unlisted_chunk_rows = int(out["unlisted_chunk_rows"])
        m.unlisted_parent_rows = int(out["unlisted_parent_rows"])
        return m

    async def retain(self, keep: int) -> list[str]:
        out = await self._rpc.call(OP_RETAIN, keep=keep)
        return [str(v) for v in out["removed"]]

    async def record_gate_run(
        self, index_version: str, passed: bool, metrics: dict[str, Any]
    ) -> str:
        return await self._inner.record_gate_run(index_version, passed, metrics)

    def alias_tx(self) -> AbstractAsyncContextManager[Conn]:
        return self._inner.alias_tx()

    async def live(self, c: Any) -> tuple[str, str | None] | None:
        return await self._inner.live(c)

    async def version_row(self, c: Any, index_version: str) -> dict[str, Any] | None:
        return await self._inner.version_row(c, index_version)

    async def has_partition(self, c: Any, index_version: str) -> bool:
        return await self._inner.has_partition(c, index_version)

    async def set_alias(self, c: Any, index_version: str, previous: str | None) -> None:
        await self._inner.set_alias(c, index_version, previous)
