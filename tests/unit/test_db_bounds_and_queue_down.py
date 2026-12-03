"""R5-2 and R5-7: a down queue is a 503 that leaves no dead job; a stalled DB is bounded."""

import asyncio
import time
from typing import Any

import pytest

from rag_platform.adapters import _pg
from rag_platform.db_pool_settings import DbPoolSettings
from rag_platform.domain.errors import UpstreamUnavailable
from rag_platform.services.ingest.jobs import IngestJob, JobStatus
from rag_platform.services.ingest.submit import submit_upload

DSN = "postgresql://rag_svc:pw@127.0.0.1:1/db"


class _Store:
    async def put(self, tenant_id: str, data: bytes, mime: str) -> str:
        return "a" * 64


class _Docs:
    async def get_by_hash(self, tenant_id: str, doc_hash: str) -> None:
        return None


class _Jobs:
    def __init__(self) -> None:
        self.rows: dict[str, str] = {}

    async def create(self, job: IngestJob) -> bool:
        if job.job_id in self.rows:
            return False
        self.rows[job.job_id] = JobStatus.QUEUED
        return True

    async def status(self, tenant_id: str, job_id: str) -> str | None:
        return self.rows.get(job_id)

    async def set_status(
        self, tenant_id: str, job_id: str, status: str, *, error: str | None = None
    ) -> None:
        self.rows[job_id] = status

    async def requeue(self, tenant_id: str, job_id: str) -> None:
        self.rows[job_id] = JobStatus.QUEUED


class _Queue:
    def __init__(self, fail: bool) -> None:
        self.fail = fail
        self.sent: list[IngestJob] = []

    async def publish(self, job: IngestJob) -> str:
        if self.fail:
            raise ConnectionError("redis down")
        self.sent.append(job)
        return "1-0"


async def _submit(jobs: _Jobs, queue: _Queue) -> Any:
    return await submit_upload(
        store=_Store(), jobs=jobs, queue=queue, docs=_Docs(),  # type: ignore[arg-type]
        tenant_id="t1", filename="a.txt", data=b"hello", acl_labels=("internal",),
    )  # fmt: skip


async def test_queue_down_is_503_and_leaves_no_queued_job() -> None:
    jobs = _Jobs()
    with pytest.raises(UpstreamUnavailable) as ei:
        await _submit(jobs, _Queue(fail=True))
    assert ei.value.status_code == 503 and ei.value.retry_after == 5
    assert list(jobs.rows.values()) == [JobStatus.FAILED]


async def test_queue_and_db_both_down_still_503(monkeypatch: pytest.MonkeyPatch) -> None:
    jobs = _Jobs()

    async def boom(*a: Any, **k: Any) -> None:
        raise ConnectionError("pg down")

    monkeypatch.setattr(jobs, "set_status", boom)
    with pytest.raises(UpstreamUnavailable) as ei:
        await _submit(jobs, _Queue(fail=True))
    assert ei.value.status_code == 503 and ei.value.retry_after == 5
    assert isinstance(ei.value.__cause__, ConnectionError)


async def test_retry_after_the_queue_recovers_runs_the_same_job_once() -> None:
    jobs = _Jobs()
    with pytest.raises(UpstreamUnavailable):
        await _submit(jobs, _Queue(fail=True))
    q = _Queue(fail=False)
    sub = await _submit(jobs, q)
    assert len(jobs.rows) == 1 and len(q.sent) == 1 and q.sent[0].job_id == sub.job_id
    assert jobs.rows[sub.job_id] == JobStatus.QUEUED


async def test_normal_publish_unchanged() -> None:
    jobs, q = _Jobs(), _Queue(fail=False)
    sub = await _submit(jobs, q)
    assert not sub.duplicate and len(q.sent) == 1


@pytest.fixture(autouse=True)
def _clean() -> Any:
    _pg._BOUNDS.clear()
    yield
    _pg._BOUNDS.clear()


async def _bounded(deadline: float) -> None:
    s = DbPoolSettings(db_pool_enabled=False, db_request_deadline_s=deadline)
    await _pg.open_pool(DSN, s, bounded=True)


async def test_stalled_connect_is_503_within_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    async def never(*a: Any, **kw: Any) -> Any:
        seen.update(kw)
        await asyncio.sleep(3600)

    monkeypatch.setattr(_pg.psycopg.AsyncConnection, "connect", never)
    await _bounded(0.5)
    t0 = time.perf_counter()
    with pytest.raises(UpstreamUnavailable) as ei:
        async with _pg.tx(DSN, tenant_id="t1"):
            pass
    assert time.perf_counter() - t0 < 2
    assert ei.value.status_code == 503 and ei.value.retry_after == 5
    assert seen["options"] == "-c statement_timeout=10000"


class _Hung:
    async def __aenter__(self) -> "_Hung":
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None

    async def execute(self, *a: Any, **k: Any) -> Any:
        await asyncio.sleep(3600)


async def test_stalled_statement_is_503(monkeypatch: pytest.MonkeyPatch) -> None:
    async def connect(*a: Any, **kw: Any) -> _Hung:
        return _Hung()

    monkeypatch.setattr(_pg.psycopg.AsyncConnection, "connect", connect)
    await _bounded(0.5)
    with pytest.raises(UpstreamUnavailable):
        async with _pg.tx(DSN, tenant_id="t1"):  # SET_TENANT never answers
            pass


async def test_other_timeouts_and_unbounded_paths_are_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    async def connect(*a: Any, **kw: Any) -> Any:
        seen.update(kw)
        raise TimeoutError("not ours")

    monkeypatch.setattr(_pg.psycopg.AsyncConnection, "connect", connect)
    with pytest.raises(TimeoutError):  # worker: never registered as bounded
        async with _pg.tx(DSN, tenant_id="t1"):
            pass
    assert "options" not in seen
    await _bounded(5)
    seen.clear()
    with pytest.raises(TimeoutError):  # raised inside the deadline: not mapped
        async with _pg.tx(DSN, tenant_id="t1"):
            pass
    with pytest.raises(TimeoutError):  # owner/admin (role=None) is never bounded
        async with _pg.tx(DSN, role=None):
            pass


def test_bounds_settings_defaults() -> None:
    s = DbPoolSettings()
    assert s.db_statement_timeout_ms == 10_000 and s.db_request_deadline_s == 15.0
