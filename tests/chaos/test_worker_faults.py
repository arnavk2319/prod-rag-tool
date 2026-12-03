"""Ingest worker, queue and embedder faults. The first group runs without a database (stub
pipeline, fake queue); the `integration` group uses the real pipeline on a throwaway Postgres."""

import asyncio
from typing import Any

import psycopg
import pytest
from ingest_helpers import (  # type: ignore[import-not-found]
    LABELS,
    CountingEmbedder,
    SimulatedKill,
    make_stack,
    q,
    text_for,
)
from psycopg.rows import dict_row
from structlog.testing import capture_logs

from rag_platform.adapters.fake_job_queue import FakeJobQueue
from rag_platform.adapters.policy_fakes import FakeRegistryMirror
from rag_platform.adapters.sql_upload_access import list_documents
from rag_platform.domain.errors import UpstreamUnavailable
from rag_platform.services.ingest.jobs import IngestJob, job_id_for
from rag_platform.services.ingest.pipeline import PipelineConfig
from rag_platform.worker.ingest_worker import IngestWorker

SHA = "c" * 64


def _job() -> IngestJob:
    return IngestJob(
        job_id=job_id_for("t1", SHA), tenant_id="t1", raw_sha256=SHA, filename="a.txt",
        acl_labels=("staff",),
    )  # fmt: skip


class StubPipeline:
    """Records processed jobs; `faults` are raised one per call, then it succeeds."""

    def __init__(self, *faults: BaseException, stop: asyncio.Event | None = None) -> None:
        self.faults, self.done, self.stop = list(faults), [], stop

    async def process(self, job: IngestJob) -> str:
        if self.faults:
            raise self.faults.pop(0)
        self.done.append(job.job_id)
        if self.stop:
            self.stop.set()  # ends the worker loop deterministically: no polling, no sleeping
        return "done"


def _worker(queue: Any, pipeline: Any) -> IngestWorker:
    return IngestWorker(queue, pipeline, consumer="w1", claim_idle_ms=0, block_ms=0)


async def test_worker_crash_leaves_message_pending_and_restart_redelivers() -> None:
    queue, pipe = FakeJobQueue(), StubPipeline(SimulatedKill())
    await queue.publish(_job())
    with pytest.raises(SimulatedKill):
        await _worker(queue, pipe).run_once()
    assert queue.pending_ids() == ["1-0"] and not queue.acked  # never acked before terminal
    assert await _worker(queue, pipe).run_once() is True  # the restarted worker reclaims it
    assert pipe.done == [_job().job_id] and queue.acked == ["1-0"] and not queue.pending_ids()


async def test_worker_ack_failure_redelivers_and_pipeline_is_idempotent() -> None:
    class AckDown(FakeJobQueue):
        down = True

        async def ack(self, message_id: str) -> None:
            if self.down:
                raise ConnectionError("redis down")
            await super().ack(message_id)

    queue, pipe = AckDown(), StubPipeline()
    await queue.publish(_job())
    with pytest.raises(ConnectionError):
        await _worker(queue, pipe).run_once()
    queue.down = False
    assert await _worker(queue, pipe).run_once() is True
    assert queue.acked == [
        "1-0"
    ]  # redelivered and acked; a real pipeline returns the terminal state


async def test_worker_loop_survives_queue_down_with_exponential_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FlakyQueue(FakeJobQueue):
        failures = 3

        async def claim(self, consumer: str, **kw: Any) -> Any:
            if self.failures:
                self.failures -= 1
                raise ConnectionError("redis://:s3cret@queue:6379 refused")
            return await super().claim(consumer, **kw)

    stop, naps = asyncio.Event(), []
    queue, pipe = FlakyQueue(), StubPipeline(stop=stop)
    await queue.publish(_job())

    async def nap(s: float) -> None:  # replaces the real backoff sleep: no wall-clock waiting
        naps.append(s)

    monkeypatch.setattr("rag_platform.worker.ingest_worker.asyncio.sleep", nap)

    with capture_logs() as logs:
        await asyncio.wait_for(_worker(queue, pipe).run(stop), timeout=5)
    assert naps == [1.0, 2.0, 4.0] and pipe.done == [_job().job_id]
    assert "s3cret" not in repr(logs) and all(
        e["event"] == "ingest_worker_error" and e["error_type"] == "ConnectionError" for e in logs
    )


async def test_worker_loop_keeps_running_after_a_pipeline_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def nap(s: float) -> None:
        return None

    monkeypatch.setattr("rag_platform.worker.ingest_worker.asyncio.sleep", nap)
    stop = asyncio.Event()
    queue, pipe = FakeJobQueue(), StubPipeline(RuntimeError("boom"), stop=stop)
    await queue.publish(_job())

    await asyncio.wait_for(_worker(queue, pipe).run(stop), timeout=5)
    assert pipe.done and queue.acked == ["1-0"]  # failed once (left pending), redelivered, acked


# --- real pipeline on Postgres ------------------------------------------------------------------

db = pytest.mark.usefixtures("dsn")


@pytest.mark.integration
@db
async def test_kill_worker_mid_ingest_then_restart_completes_the_job_once(dsn: str) -> None:
    emb = CountingEmbedder()
    emb.kill_on_call = 2  # dies after the first embed batch, before the ack
    s = make_stack(dsn, emb)
    await s.upload("a.txt", text_for("alpha"))
    with pytest.raises(SimulatedKill):
        await s.worker.run_once()
    assert q(dsn, "SELECT status FROM ingest_jobs")[0][0] == "running"
    emb.kill_on_call = None
    assert await s.worker.run_once() is True and await s.worker.run_once() is False
    assert q(dsn, "SELECT status FROM ingest_jobs")[0][0] == "done"
    assert q(dsn, "SELECT count(*) FROM documents")[0][0] == 1
    assert q(dsn, "SELECT count(*) FROM index_versions")[0][0] == 1
    n, distinct = q(dsn, "SELECT count(*), count(DISTINCT chunk_id) FROM chunks")[0]
    assert n and n == distinct  # redelivery did not duplicate chunks


@pytest.mark.integration
@db
async def test_partial_embedder_failure_fails_the_job_cleanly_and_worker_moves_on(
    dsn: str,
) -> None:
    class Flaky(CountingEmbedder):
        async def embed(self, texts: Any) -> Any:
            if self.calls == 1:  # first batch embedded, second batch fails
                self.calls += 1
                raise RuntimeError("embedder OOM while embedding river0 secret chunk text")
            return await super().embed(texts)

    s = make_stack(dsn, Flaky())
    await s.upload("a.txt", text_for("alpha"))
    with capture_logs() as logs:
        assert await s.worker.run_once() is True
    status, error = q(dsn, "SELECT status, error FROM ingest_jobs")[0]
    assert status == "failed" and error == "RuntimeError"  # class name only, never the message
    assert "secret chunk text" not in repr(logs) and s.queue.acked == ["1-0"]
    assert q(dsn, "SELECT count(*) FROM index_alias")[0][0] == 0  # nothing went live
    await s.upload("b.txt", text_for("bravo"))  # the worker is not wedged
    assert await s.worker.run_once() is True
    assert q(dsn, "SELECT status FROM ingest_jobs ORDER BY created_at DESC LIMIT 1")[0][0] == "done"


@pytest.mark.integration
@db
async def test_queue_down_at_submit_then_client_retry_publishes_and_completes(dsn: str) -> None:
    s = make_stack(dsn)
    real = s.queue.publish

    async def down(job: IngestJob) -> str:
        raise ConnectionError("redis down")

    s.queue.publish = down  # type: ignore[method-assign]
    with pytest.raises(UpstreamUnavailable) as ei:  # a 503 with Retry-After at the API
        await s.upload("a.txt", text_for("alpha"))
    assert ei.value.retry_after == 5 and isinstance(ei.value.__cause__, ConnectionError)
    # never a queued job without a message: marked failed, so the same bytes re-run it
    assert q(dsn, "SELECT status FROM ingest_jobs")[0][0] == "failed"
    assert q(dsn, "SELECT count(*) FROM documents")[0][0] == 0
    s.queue.publish = real  # type: ignore[method-assign]
    await s.upload("a.txt", text_for("alpha"))  # the retry re-queues and publishes
    assert s.queue.pending_ids() == ["1-0"] or len(s.queue._msgs) == 1  # noqa: SLF001
    assert await s.worker.run_once() is True and await s.worker.run_once() is False
    assert q(dsn, "SELECT status FROM ingest_jobs")[0][0] == "done"
    assert q(dsn, "SELECT count(*) FROM documents")[0][0] == 1


@pytest.mark.integration
@db
async def test_mlflow_down_does_not_fail_ingest(dsn: str, monkeypatch: pytest.MonkeyPatch) -> None:
    async def explode(self: Any, policy: Any) -> str:
        raise ConnectionError("mlflow unreachable")

    monkeypatch.setattr(FakeRegistryMirror, "register_candidate", explode)
    s = make_stack(dsn)
    await s.upload("a.txt", text_for("alpha"))
    assert await s.worker.run_once() is True
    assert q(dsn, "SELECT status FROM ingest_jobs")[0][0] == "done"


class _Transient(CountingEmbedder):
    """Raises UpstreamUnavailable on the first `fail` calls, then embeds normally."""

    def __init__(self, fail: int) -> None:
        super().__init__()
        self.left = fail

    async def embed(self, texts: Any) -> Any:
        if self.left > 0:
            self.left -= 1
            raise UpstreamUnavailable("redis unavailable")
        return await super().embed(texts)


def _cfg(retries: int = 3) -> PipelineConfig:
    return PipelineConfig(embed_batch_size=2, transient_retries=retries, transient_backoff_s=0.0)


async def _listed(dsn: str) -> list[str]:
    async with await psycopg.AsyncConnection.connect(dsn, row_factory=dict_row) as c:
        rows = await list_documents(
            c, "t1", "u", sorted(LABELS), admin=True, status=None, after=None, limit=10
        )
    return [r["status"] for r in rows]


@pytest.mark.integration
@db
async def test_transient_upstream_error_is_retried_and_the_job_completes(dsn: str) -> None:
    s = make_stack(dsn, _Transient(2), _cfg())
    await s.upload("a.txt", text_for("alpha"))
    with capture_logs() as logs:
        assert await s.worker.run_once() is True
    assert q(dsn, "SELECT status, error FROM ingest_jobs")[0] == ("done", None)
    assert [x["event"] for x in logs].count("ingest_job_retry") == 2


@pytest.mark.integration
@db
async def test_exhausted_retries_mark_the_document_failed_and_reupload_recovers(dsn: str) -> None:
    emb = _Transient(99)
    s = make_stack(dsn, emb, _cfg(retries=2))
    await s.upload("a.txt", text_for("alpha"))
    assert await s.worker.run_once() is True
    assert q(dsn, "SELECT status, error FROM ingest_jobs")[0] == ("failed", "UpstreamUnavailable")
    assert await _listed(dsn) == ["failed"]  # was `indexing` forever
    emb.left = 0  # the upstream is back; the same bytes are accepted again
    again = await s.upload("a.txt", text_for("alpha"))
    assert again.duplicate is False
    assert await s.worker.run_once() is True
    assert q(dsn, "SELECT status FROM ingest_jobs")[0][0] == "done"
    assert await _listed(dsn) == ["indexing"]  # staged, awaiting the admin commit


async def test_redis_restart_mid_queue_worker_self_heals_and_keeps_consuming() -> None:
    """R5-1: Redis restarts without persistence (stream and group gone) while the worker runs."""
    from rag_platform.adapters.redis_job_queue import RedisJobQueue
    from tests.unit.test_ingest_queue_worker import RestartableRedis

    r = RestartableRedis()
    queue = RedisJobQueue(r, stream="s", group="g")  # type: ignore[arg-type]
    stop = asyncio.Event()
    pipe = StubPipeline()
    worker = IngestWorker(queue, pipe, consumer="w1", block_ms=0)  # type: ignore[arg-type]
    await queue.publish(_job())
    assert await worker.run_once() is True  # healthy before the restart
    r.restart()
    r.down = 1  # the first call after the restart also fails (connection refused)
    new = _job().model_copy(update={"job_id": job_id_for("t1", "d" * 64), "raw_sha256": "d" * 64})
    with capture_logs() as logs:
        with pytest.raises(Exception, match="refused"):
            await worker.run_once()
        await r.xadd("s", {"job": new.model_dump_json()})  # a new upload after the restart
        pipe.stop = stop
        await asyncio.wait_for(worker.run(stop), timeout=5)
    assert pipe.done == [_job().job_id, new.job_id] and r.groups == {"g"}
    assert r.group_calls == 2  # created once before the restart, once after it
    assert all(e["event"] != "ingest_worker_error" or e["error_type"] for e in logs)
