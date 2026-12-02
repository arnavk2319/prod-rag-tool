"""Accept an upload: size check, store raw bytes, create the job once, publish it.

Same bytes for the same tenant map to the same job id, so a re-submit creates no second job,
document or chunk. A failed or rejected job, or a document that was deleted, may be re-run.
"""

import asyncio
import hashlib
from dataclasses import dataclass
from typing import Protocol

import structlog

from rag_platform.domain.documents import Document
from rag_platform.domain.errors import Conflict, UpstreamUnavailable, ValidationFailed
from rag_platform.domain.policy import PolicyRepository
from rag_platform.services.ingest.jobs import (
    IngestJob,
    JobQueue,
    JobStatus,
    JobStore,
    job_id_for,
    latest_version_rejected,
    next_attempt,
)
from rag_platform.services.ingest.parsers import MAX_UPLOAD_BYTES
from rag_platform.services.ingest.reasons import Reason

# A hung broker must fail here (503, job marked failed), inside the API request deadline.
PUBLISH_TIMEOUT_S = 5.0


class _Store(Protocol):
    async def put(self, tenant_id: str, data: bytes, mime: str) -> str: ...


class _Docs(Protocol):
    async def get_by_hash(self, tenant_id: str, doc_hash: str) -> Document | None: ...


@dataclass(frozen=True)
class Submitted:
    job_id: str
    raw_sha256: str
    duplicate: bool  # True: an earlier submit of these bytes already owns the job


async def _unpublished(jobs: JobStore, job: IngestJob, *, was_queued: bool) -> None:
    """The job was queued by this request but never published: mark it failed so the client's
    retry re-runs it (a failed job is re-queued by the same content hash) instead of leaving a
    queued job that no worker will ever see. A job that was already queued before this request
    is left alone. No document row exists yet: the worker creates it."""
    if not was_queued:
        return
    try:
        await jobs.set_status(
            job.tenant_id, job.job_id, JobStatus.FAILED, error="queue_unavailable"
        )
    except Exception as exc:  # noqa: BLE001  (the caller's 503 must survive a second fault)
        structlog.get_logger().warning("ingest_job_unmark_failed", error_type=type(exc).__name__)


async def submit_upload(
    *,
    store: _Store,
    jobs: JobStore,
    queue: JobQueue,
    docs: _Docs,
    tenant_id: str,
    filename: str,
    data: bytes,
    acl_labels: tuple[str, ...],
    mime: str = "application/octet-stream",
    max_bytes: int = MAX_UPLOAD_BYTES,
    policies: PolicyRepository | None = None,
    may_revive: bool = True,
) -> Submitted:
    if len(data) > max_bytes:
        raise ValidationFailed(Reason.FILE_TOO_LARGE.value)
    if not may_revive:  # deleting needs admin, so bringing a retired document back does too
        prior = await docs.get_by_hash(tenant_id, hashlib.sha256(data).hexdigest())
        if prior is not None and prior.status == "retired":
            raise Conflict("this document was deleted; an admin must re-upload it")
    sha = await store.put(tenant_id, data, mime)
    job = IngestJob(
        job_id=job_id_for(tenant_id, sha),
        tenant_id=tenant_id,
        raw_sha256=sha,
        filename=filename,
        acl_labels=acl_labels,
    )
    created = await jobs.create(job)
    if not created:
        status = await jobs.status(tenant_id, job.job_id)
        doc = await docs.get_by_hash(tenant_id, sha)
        rerun = status in (JobStatus.FAILED, JobStatus.REJECTED) or (
            status in JobStatus.TERMINAL and doc is not None and doc.status == "retired"
        )
        if (  # done, but the commit gate rejected its version: stage it again, never a dead job
            not rerun
            and status == JobStatus.DONE
            and policies is not None
            and await latest_version_rejected(policies, job.job_id)
        ):
            rerun = True
        if rerun:
            job = job.model_copy(
                update={"attempt": await next_attempt(policies, job.job_id) if policies else 0}
            )
            await jobs.requeue(tenant_id, job.job_id)
        elif status != JobStatus.QUEUED:
            return Submitted(job.job_id, sha, duplicate=True)
    try:
        # a duplicate message for a queued job is harmless: process() dedups
        await asyncio.wait_for(queue.publish(job), PUBLISH_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001  (any broker fault: connection, timeout, protocol)
        await _unpublished(jobs, job, was_queued=created or rerun)
        raise UpstreamUnavailable("ingest queue unavailable", retry_after=5) from exc
    return Submitted(job.job_id, sha, duplicate=not created and not rerun)
