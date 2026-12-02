"""`python -m rag_platform.worker`: the ingest worker process (Redis stream consumer)."""

import asyncio
import socket

import structlog

from rag_platform.adapters._pg import close_pools, open_pool
from rag_platform.adapters.embedders import warm_up
from rag_platform.adapters.mlflow_mirror import shutdown_pool
from rag_platform.adapters.redis_job_queue import RedisJobQueue
from rag_platform.auth.boot_guard import assert_urls_have_passwords
from rag_platform.domain.errors import EmbedderUnavailable
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.logging_setup import configure_logging
from rag_platform.settings import get_settings
from rag_platform.worker.heartbeat import HeartbeatWriter, ttl_for
from rag_platform.worker.ingest_worker import IngestWorker
from rag_platform.worker.resync import resync_loop
from rag_platform.worker.wiring import Ingest


async def _main() -> None:
    s = get_settings()
    assert_urls_have_passwords(s)  # prod refuses a DB or Redis URL with no password
    ing = get_ingest_settings()
    configure_logging(s.log_level)
    await open_pool(s.database_url)  # worker's app-role connections only; owner work is via dbadmin
    queue = RedisJobQueue.from_url(s.redis_url, stream=ing.ingest_stream, group=ing.ingest_group)
    try:
        await warm_up(s)
    except EmbedderUnavailable:  # fail closed: each ingest job fails before writing any chunk
        structlog.get_logger(__name__).error("embedder_warmup_failed")
    ingest = Ingest(s)
    heartbeat = HeartbeatWriter.from_url(
        s.redis_url, socket.gethostname(),
        interval_s=s.worker_heartbeat_interval_s,
        ttl_s=ttl_for(s.worker_heartbeat_stale_s),
    )  # fmt: skip
    worker = IngestWorker(
        queue, ingest.pipeline, consumer=socket.gethostname(),
        claim_idle_ms=ing.ingest_claim_idle_ms,
        heartbeat=heartbeat,
    )  # fmt: skip
    stop = asyncio.Event()
    resync = asyncio.create_task(
        resync_loop(
            ingest.policies,
            ingest.mirror,
            stop,
            interval_s=ing.mlflow_resync_interval_s,
            budget_s=ing.mlflow_resync_budget_s,
        )  # fmt: skip
    )
    beating = asyncio.create_task(heartbeat.run(stop))  # keeps beating while a long job runs
    try:
        await worker.run(stop)
    finally:
        stop.set()
        await resync
        await beating
        await heartbeat.aclose()
        shutdown_pool()
        await close_pools()


if __name__ == "__main__":
    asyncio.run(_main())
