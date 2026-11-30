"""Periodic MLflow re-sync: retry policies whose mirror call failed or timed out (R3-2).

The mirror is best effort at commit time. This loop is the outbox runner, so a version whose
registry call timed out is retried until it syncs. Every step is idempotent (reuse by source,
alias set), so overlapping with a commit-time sync cannot duplicate a version.
"""

import asyncio
import contextlib

import structlog

from rag_platform.domain.policy import PolicyRepository, RegistryMirror
from rag_platform.services.policy_gate import sync_pending

_log = structlog.get_logger(__name__)


async def resync_loop(
    repo: PolicyRepository,
    mirror: RegistryMirror,
    stop: asyncio.Event,
    *,
    interval_s: float,
    limit: int = 50,
) -> None:
    """Run `sync_pending` every `interval_s` until `stop`. Never raises; 0 disables it."""
    if interval_s <= 0:
        return
    while not stop.is_set():
        try:
            done = await sync_pending(repo, mirror, limit)
            if done:
                _log.info("mlflow_resync", synced=done)
        except Exception as e:  # noqa: BLE001 - never take the worker down
            _log.warning("mlflow_resync_error", error_type=type(e).__name__)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
