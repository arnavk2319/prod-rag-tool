"""Periodic MLflow re-sync, the only caller of the registry mirror (ADR-0014, R3-2, R4-3).

Ingest, commit and rollback only write the policy row with `mlflow_synced=false` (the outbox
marker). This loop runs in its own task, so an MLflow outage never delays a job. Each cycle has a
wall-clock budget and stops at the first failure; the sleep then backs off and resets on success.
While backing off, a mirror that offers `reachable()` is probed once per base interval, and the
first success resets the delay and runs a cycle at once, so catch-up starts within one base
interval of MLflow returning (T-069). Without a probe the full backed-off delay applies.
Every step is idempotent (reuse by source, alias set), so overlapping cycles cannot duplicate a
version. Aliases can lag a commit by up to one interval.
"""

import asyncio
import contextlib

import structlog

from rag_platform.domain.policy import PolicyRepository, RegistryMirror
from rag_platform.services.policy_gate import sync_cycle

_log = structlog.get_logger(__name__)
MAX_BACKOFF_FACTOR = 8


async def _probe(mirror: RegistryMirror) -> bool:
    """True when the mirror's optional cheap `reachable()` check passes. Never raises."""
    check = getattr(mirror, "reachable", None)
    if check is None:
        return False
    try:
        return bool(await check())
    except Exception:  # noqa: BLE001 - a failed probe just means keep backing off
        return False


async def _sleep(stop: asyncio.Event, wait_s: float) -> bool:
    """Wait up to `wait_s`; True when `stop` was set."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=wait_s)
    return stop.is_set()


async def resync_loop(
    repo: PolicyRepository,
    mirror: RegistryMirror,
    stop: asyncio.Event,
    *,
    interval_s: float,
    limit: int = 50,
    budget_s: float = 30.0,
) -> None:
    """Run `sync_pending` every `interval_s` until `stop`. Never raises; 0 disables it."""
    if interval_s <= 0:
        return
    delay = interval_s
    repointed: dict[str, str] = {}  # last policy `candidate` was pointed at; lost on restart
    while not stop.is_set():
        try:
            res = await sync_cycle(repo, mirror, limit, budget_s, repointed)
            if res.synced:
                _log.info("mlflow_resync", synced=res.synced)
            delay = min(delay * 2, interval_s * MAX_BACKOFF_FACTOR) if res.failed else interval_s
        except Exception as e:  # noqa: BLE001 - never take the worker down
            _log.warning("mlflow_resync_error", error_type=type(e).__name__)
            delay = min(delay * 2, interval_s * MAX_BACKOFF_FACTOR)
        if delay <= interval_s or getattr(mirror, "reachable", None) is None:
            await _sleep(stop, delay)
            continue
        waited = 0.0  # backing off: probe every base interval, resume early once reachable
        while waited < delay and not stop.is_set():
            step = min(interval_s, delay - waited)
            if await _sleep(stop, step):
                break
            waited += step
            if waited < delay and await _probe(mirror):
                _log.info("mlflow_resync_reachable")
                delay = interval_s
                break
