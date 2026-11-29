"""Wiring for the admin routes: the commit service and the health inputs (overridable in tests).

The API holds no owner credential (ADR-0010): owner-only steps run in `dbadmin` over Redis RPC.
"""

from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated

from fastapi import Depends
from redis.asyncio import Redis

from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror
from rag_platform.adapters.redis_privileged_rpc import PrivilegedClient
from rag_platform.adapters.rpc_index_version_store import RpcIndexVersionStore
from rag_platform.adapters.sql_audit import SqlAuditLog
from rag_platform.adapters.sql_index_versions import SqlIndexVersionStore
from rag_platform.adapters.sql_policy_repository import SqlPolicyRepository
from rag_platform.domain.policy import RegistryMirror
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.services.index_versions import IndexVersionService
from rag_platform.services.policy_gate import PolicyGate
from rag_platform.settings import get_settings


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


@lru_cache
def _service() -> IndexVersionService:
    s = get_settings()
    policies = SqlPolicyRepository(s.database_url)
    mirror: RegistryMirror = MlflowRegistryMirror(s.mlflow_tracking_uri)
    gate = PolicyGate(policies, SqlAuditLog(s.database_url), _SystemClock(), mirror)
    store = RpcIndexVersionStore(SqlIndexVersionStore(s.database_url), get_privileged_client())
    return IndexVersionService(store, policies, gate)


def get_index_version_service() -> IndexVersionService:
    return _service()


VersionService = Annotated[IndexVersionService, Depends(get_index_version_service)]
Privileged = Annotated[PrivilegedClient, Depends(get_privileged_client)]
