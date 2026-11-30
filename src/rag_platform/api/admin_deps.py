"""Wiring for the admin routes: the commit service and the health inputs (overridable in tests).

The API holds no owner credential (ADR-0010): owner-only steps run in `dbadmin` over Redis RPC.
"""

from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from redis.asyncio import Redis

from rag_platform.adapters.embedders import build_embedder
from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror
from rag_platform.adapters.redis_privileged_rpc import PrivilegedClient
from rag_platform.adapters.rpc_index_version_store import RpcIndexVersionStore
from rag_platform.adapters.sql_audit import SqlAuditLog
from rag_platform.adapters.sql_document_repository import SqlDocumentRepository
from rag_platform.adapters.sql_index_versions import SqlIndexVersionStore
from rag_platform.adapters.sql_ingest_jobs import SqlJobStore
from rag_platform.adapters.sql_object_store import PostgresObjectStore
from rag_platform.adapters.sql_policy_repository import SqlPolicyRepository
from rag_platform.domain.policy import RegistryMirror
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.services.index_versions import IndexVersionService
from rag_platform.services.ingest.pipeline import IngestPipeline, PipelineConfig
from rag_platform.services.policy_gate import PolicyGate
from rag_platform.settings import get_settings
from rag_platform.worker.wiring import RpcIndexWriter


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


@lru_cache
def get_privileged_client() -> PrivilegedClient:
    s = get_settings()
    ing = get_ingest_settings()
    return PrivilegedClient(
        Redis.from_url(s.redis_url, decode_responses=True), ing.admin_job_hmac_key,
        timeout_s=ing.admin_rpc_timeout_s, actor="api",
    )  # fmt: skip


def _mirror(uri: str) -> MlflowRegistryMirror:
    m = get_ingest_settings()
    return MlflowRegistryMirror(uri, m.mlflow_timeout_s, m.mlflow_attempts)


@lru_cache
def _service() -> IndexVersionService:
    s = get_settings()
    policies = SqlPolicyRepository(s.database_url)
    mirror: RegistryMirror = _mirror(s.mlflow_tracking_uri)
    gate = PolicyGate(policies, SqlAuditLog(s.database_url), _SystemClock(), mirror)
    store = RpcIndexVersionStore(SqlIndexVersionStore(s.database_url), get_privileged_client())
    return IndexVersionService(store, policies, gate)


def get_index_version_service() -> IndexVersionService:
    return _service()


VersionService = Annotated[IndexVersionService, Depends(get_index_version_service)]
Privileged = Annotated[PrivilegedClient, Depends(get_privileged_client)]


class Stager:
    """Starts a staged index version for the admin route (ADR-0010: partition DDL via dbadmin)."""

    def __init__(self, pipeline: IngestPipeline, rpc: PrivilegedClient) -> None:
        self._pipeline = pipeline
        self._rpc = rpc

    async def stage(self, version: str) -> None:
        # Declaring the policy comes before the partition RPC: refuse first when dbadmin is down
        # so nothing is half-created.
        await self._rpc.ensure_available()
        await self._pipeline.stage_version(version, f"admin stage {version}")

    async def rebase(self, version: str) -> str:
        """Re-stage a stale version on the current live one; returns the new version name."""
        await self._rpc.ensure_available()
        return await self._pipeline.rebase(version)


@lru_cache
def _stager() -> Stager:
    s = get_settings()
    policies = SqlPolicyRepository(s.database_url)
    rpc = get_privileged_client()
    gate = PolicyGate(
        policies,
        SqlAuditLog(s.database_url),
        _SystemClock(),
        _mirror(s.mlflow_tracking_uri),
    )
    writer = RpcIndexWriter(s.database_url, rpc)
    pipeline = IngestPipeline(
        store=PostgresObjectStore(s.database_url), docs=SqlDocumentRepository(s.database_url),
        jobs=SqlJobStore(s.database_url), writer=writer, gate=gate, policies=policies,
        embedder=build_embedder(s),
        config=PipelineConfig(embed_batch_size=get_ingest_settings().embed_batch_size,
                              actor="admin-stage"),
    )  # fmt: skip
    return Stager(pipeline, rpc)


def get_stager() -> Stager:
    return _stager()


StagerDep = Annotated[Stager, Depends(get_stager)]
