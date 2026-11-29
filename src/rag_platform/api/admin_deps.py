"""Wiring for the admin routes: the commit service and the health inputs (overridable in tests)."""

import os
from datetime import UTC, datetime
from functools import lru_cache
from typing import Annotated

from fastapi import Depends

from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror
from rag_platform.adapters.sql_audit import SqlAuditLog
from rag_platform.adapters.sql_index_versions import SqlIndexVersionStore
from rag_platform.adapters.sql_policy_repository import SqlPolicyRepository
from rag_platform.domain.errors import UpstreamUnavailable
from rag_platform.domain.policy import RegistryMirror
from rag_platform.services.index_versions import IndexVersionService
from rag_platform.services.policy_gate import PolicyGate
from rag_platform.settings import get_settings


class _SystemClock:
    def now(self) -> datetime:
        return datetime.now(UTC)


def admin_dsn() -> str:
    """Owner DSN (DATABASE_ADMIN_URL): partition removal and the cross-tenant chain check."""
    dsn = os.environ.get("DATABASE_ADMIN_URL", "")
    if not dsn:
        raise UpstreamUnavailable("owner database connection is not configured")
    return dsn


@lru_cache
def _service() -> IndexVersionService:
    s = get_settings()
    policies = SqlPolicyRepository(s.database_url)
    mirror: RegistryMirror = MlflowRegistryMirror(s.mlflow_tracking_uri)
    gate = PolicyGate(policies, SqlAuditLog(s.database_url), _SystemClock(), mirror)
    store = SqlIndexVersionStore(
        s.database_url, admin_dsn=os.environ.get("DATABASE_ADMIN_URL") or None
    )
    return IndexVersionService(store, policies, gate)


def get_index_version_service() -> IndexVersionService:
    return _service()


VersionService = Annotated[IndexVersionService, Depends(get_index_version_service)]
