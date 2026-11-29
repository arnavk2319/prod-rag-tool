"""The single write path for `registry_pointers` (admin PUT and `rag-registry sync`), ADR-0009."""

from typing import Any

from rag_platform.adapters import sql_registry
from rag_platform.domain.errors import Conflict
from rag_platform.services.registry import validate_ref


async def sync_pointer(
    conn: Any, *, name: str, version: str, tenant_id: str, actor: str
) -> str | None:
    """Mirror one alias change into `registry_pointers` plus audit row. Returns the old version.

    Raises Conflict when no passing `gate_runs` row is bound to this prompt version.
    """
    validate_ref(name, version)
    if not await sql_registry.has_passing_gate(conn, name, version):
        raise Conflict("prompt version has no passing gate run")
    return await sql_registry.set_pointer(
        conn, name=name, version=version, tenant_id=tenant_id, actor=actor
    )
