"""`python -m rag_platform.worker.privileged`: the `dbadmin` service (ADR-0010).

The only process that holds the owner credential, read from a file secret
(`DATABASE_ADMIN_URL_FILE`). Runs four fixed operations for signed requests and re-checks
object state itself, because it cannot verify the caller's JWT.
"""

import asyncio
import os
import socket
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from rag_platform.adapters import sql_audit
from rag_platform.adapters._pg import tx
from rag_platform.adapters.redis_privileged_rpc import Handler, PrivilegedServer
from rag_platform.adapters.sql_index_versions import SqlIndexVersionStore
from rag_platform.adapters.sql_index_writer import SqlIndexWriter
from rag_platform.adapters.sql_policy_repository import SqlPolicyRepository
from rag_platform.auth.boot_guard import assert_urls_have_passwords
from rag_platform.domain.errors import Conflict, NotFound, ValidationFailed
from rag_platform.domain.policy import PolicyStatus
from rag_platform.domain.privileged_ops import (
    KEEP_MAX,
    KEEP_MIN,
    OP_MEASURE,
    OP_PARTITION,
    OP_RETAIN,
    OP_VERIFY,
    PrivilegedRequest,
    hmac_key_problem,
)
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.logging_setup import configure_logging
from rag_platform.settings import get_settings

_VERSION = "SELECT status FROM index_versions WHERE index_version = %s"
STAGEABLE = frozenset({"building", "staged"})


def owner_dsn_from_env() -> str:
    path = os.environ.get("DATABASE_ADMIN_URL_FILE", "")
    if not path:
        raise RuntimeError("DATABASE_ADMIN_URL_FILE is not set")
    dsn = Path(path).read_text().strip()
    if not dsn:
        raise RuntimeError("owner DSN file is empty")
    return dsn


def with_timeouts(dsn: str, statement_ms: int, lock_ms: int) -> str:
    """Add libpq `options`: every owner statement is bounded (a stuck lock cannot hang dbadmin)."""
    parts = urlsplit(dsn)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "options"]
    query.append(("options", f"-c statement_timeout={statement_ms} -c lock_timeout={lock_ms}"))
    return urlunsplit(parts._replace(query=urlencode(query, quote_via=quote)))


class OwnerOps:
    """The allow-listed handlers. `dsn` is the owner connection string."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._store = SqlIndexVersionStore(dsn, role=None, admin_dsn=dsn)
        self._writer = SqlIndexWriter(dsn, role=None, admin_dsn=dsn)
        self._policies = SqlPolicyRepository(dsn, role=None)

    def handlers(self) -> dict[str, Handler]:
        return {
            OP_MEASURE: self.measure,
            OP_RETAIN: self.retain,
            OP_PARTITION: self.partition,
            OP_VERIFY: self.verify,
        }

    async def _status(self, version: str | None) -> str:
        async with tx(self._dsn, role=None) as c:
            row = await (await c.execute(_VERSION, (version,))).fetchone()
        if row is None:
            raise NotFound("index version not found")
        return str(row["status"])

    async def measure(self, req: PrivilegedRequest) -> dict[str, object]:
        version = str(req.index_version)
        await self._status(version)
        policy = await self._policies.get_for_version(version)
        if policy is None:
            raise NotFound("index version has no policy")
        if policy.status is not PolicyStatus.INDEXED:
            raise Conflict("policy is not indexed")
        tenants = sorted({d.tenant_id for d in policy.documents})
        chunks, parents = await self._store.measure_unlisted(version, tenants)
        return {"unlisted_chunk_rows": chunks, "unlisted_parent_rows": parents}

    async def retain(self, req: PrivilegedRequest) -> dict[str, object]:
        keep = req.keep
        if keep is None or not KEEP_MIN <= keep <= KEEP_MAX:
            raise ValidationFailed("keep out of bounds")
        # the store never drops the live version, its previous version or the newest `keep`
        return {"removed": await self._store.retain(keep)}

    async def partition(self, req: PrivilegedRequest) -> dict[str, object]:
        version = str(req.index_version)
        if await self._status(version) not in STAGEABLE:
            raise Conflict("version is not being staged")
        await self._writer.ensure_partition(version)
        return {"index_version": version}

    async def verify(self, _req: PrivilegedRequest) -> dict[str, object]:
        checked, bad = await sql_audit.verify_chain(self._dsn)
        return {"checked": checked, "first_bad": bad}


async def _main() -> None:
    from redis.asyncio import Redis

    s = get_settings()
    assert_urls_have_passwords(s, ("redis_url",))  # owner DSN comes from the file secret
    configure_logging(s.log_level)
    key = get_ingest_settings().admin_job_hmac_key
    problem = hmac_key_problem(key) if s.app_env == "prod" else (None if key else "key not set")
    if problem:
        raise RuntimeError(problem)
    redis = Redis.from_url(s.redis_url, decode_responses=True)
    ing = get_ingest_settings()
    dsn = with_timeouts(
        owner_dsn_from_env(), ing.admin_statement_timeout_ms, ing.admin_lock_timeout_ms
    )
    server = PrivilegedServer(
        redis, key, OwnerOps(dsn).handlers(), consumer=socket.gethostname(),
        handler_timeout_s=ing.admin_handler_timeout_s,
    )  # fmt: skip
    await server.run(asyncio.Event())


if __name__ == "__main__":
    asyncio.run(_main())
