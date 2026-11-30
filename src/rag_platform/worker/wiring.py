"""Build the real ingest pipeline from settings (shared by the worker process and `make seed`)."""

from datetime import UTC, datetime

from redis.asyncio import Redis

from rag_platform.adapters._pg import tx
from rag_platform.adapters.embedders import build_embedder
from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror
from rag_platform.adapters.redis_privileged_rpc import PrivilegedClient
from rag_platform.adapters.sql_audit import SqlAuditLog
from rag_platform.adapters.sql_document_repository import SqlDocumentRepository
from rag_platform.adapters.sql_index_writer import SqlIndexWriter
from rag_platform.adapters.sql_ingest_jobs import SqlJobStore
from rag_platform.adapters.sql_object_store import PostgresObjectStore
from rag_platform.adapters.sql_policy_repository import SqlPolicyRepository
from rag_platform.domain.privileged_ops import OP_PARTITION
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.services.ingest.pipeline import IngestPipeline, PipelineConfig
from rag_platform.services.policy_gate import PolicyGate
from rag_platform.settings import Settings

_LIVE_SQL = "SELECT index_version FROM index_alias WHERE alias = 'live'"


class _Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)


class RpcIndexWriter(SqlIndexWriter):
    """Partition DDL needs the owner: ask `dbadmin` (ADR-0010); everything else is the app role."""

    def __init__(self, dsn: str, rpc: PrivilegedClient) -> None:
        super().__init__(dsn)
        self._rpc = rpc

    async def ensure_partition(self, index_version: str) -> None:
        await self._rpc.call(OP_PARTITION, index_version=index_version)


class Ingest:
    """The adapters one ingest process needs, built once from settings."""

    def __init__(self, s: Settings, *, admin_dsn: str | None = None) -> None:
        """`admin_dsn` (operator host only, e.g. `make seed`) runs partition DDL directly; the
        worker leaves it unset and asks `dbadmin` over Redis."""
        dsn = s.database_url
        self.dsn = dsn
        self.store = PostgresObjectStore(dsn)
        self.jobs = SqlJobStore(dsn)
        self.docs = SqlDocumentRepository(dsn)
        self.policies = SqlPolicyRepository(dsn)
        mset = get_ingest_settings()
        self.mirror = MlflowRegistryMirror(
            s.mlflow_tracking_uri, mset.mlflow_timeout_s, mset.mlflow_attempts
        )
        gate = PolicyGate(self.policies, SqlAuditLog(dsn), _Clock(), self.mirror)
        self.gate = gate
        writer: SqlIndexWriter
        if admin_dsn:
            writer = SqlIndexWriter(dsn, admin_dsn=admin_dsn)
        else:
            ing = get_ingest_settings()
            rpc = PrivilegedClient(
                Redis.from_url(s.redis_url, decode_responses=True), ing.admin_job_hmac_key,
                timeout_s=ing.admin_rpc_timeout_s, actor="ingest-worker",
            )  # fmt: skip
            writer = RpcIndexWriter(dsn, rpc)
        self.pipeline = IngestPipeline(
            store=self.store, docs=self.docs, jobs=self.jobs, writer=writer,
            gate=gate, policies=self.policies, embedder=build_embedder(s),
            config=PipelineConfig(embed_batch_size=get_ingest_settings().embed_batch_size),
            base_version=self.base_version,
        )  # fmt: skip

    async def base_version(self) -> str | None:
        """The live version: a staged version extends it, so its parent is the live alias."""
        async with tx(self.dsn) as conn:
            row = await (await conn.execute(_LIVE_SQL)).fetchone()
        return str(row["index_version"]) if row else None
