"""`python -m rag_platform.worker`: the ingest worker process (Redis stream consumer)."""

import asyncio
import socket

from rag_platform.adapters.redis_job_queue import RedisJobQueue
from rag_platform.ingest_settings import get_ingest_settings
from rag_platform.logging_setup import configure_logging
from rag_platform.settings import get_settings
from rag_platform.worker.ingest_worker import IngestWorker
from rag_platform.worker.wiring import Ingest


async def _main() -> None:
    s = get_settings()
    ing = get_ingest_settings()
    configure_logging(s.log_level)
    queue = RedisJobQueue.from_url(s.redis_url, stream=ing.ingest_stream, group=ing.ingest_group)
    worker = IngestWorker(
        queue, Ingest(s).pipeline, consumer=socket.gethostname(),
        claim_idle_ms=ing.ingest_claim_idle_ms,
    )  # fmt: skip
    await worker.run(asyncio.Event())


if __name__ == "__main__":
    asyncio.run(_main())
