"""MLflow registry mirror for pipeline policies (best effort; never raises). ADR-0006."""

import asyncio
import atexit
import contextlib
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from rag_platform.domain.policy import PipelinePolicy

log = logging.getLogger(__name__)
MODEL_NAME = "rag-index-policy"
TAG_REASON_MAX = 100
SOURCE_SCHEME = "rag-index-policy"
_create_lock = threading.Lock()  # one creator per process; other processes are handled by re-get
_write_lock = threading.Lock()  # one registry writer per process (also covers a timed-out thread)
# dedicated pool: a hung registry call cannot starve other to_thread work in the worker
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="mlflow-mirror")


def shutdown_pool() -> None:
    """Release the mirror threads at worker shutdown without waiting on a hung call."""
    _pool.shutdown(wait=False, cancel_futures=True)


atexit.register(shutdown_pool)
RETRY_BASE_S = 0.5  # backoff before attempt n+1 is RETRY_BASE_S * 2**n, capped at RETRY_MAX_S
RETRY_MAX_S = 8.0


def tags_for(p: PipelinePolicy) -> dict[str, str]:
    """Ids, versions and a truncated operator reason only; never document text."""
    return {
        "policy_hash": p.policy_hash,
        "change_kind": p.change_kind.value,
        "embedder": f"{p.embedder_id}@{p.embedder_version}",
        "chunker_version": p.chunker_version,
        "index_version": p.index_version,
        "reason": p.change_reason[:TAG_REASON_MAX],
    }


def source_for(p: PipelinePolicy) -> str:
    """A URI MLflow 3.x accepts as a model version source; it names the policy, nothing is stored.

    `mlflow-artifacts:/...` is rejected by the server (it requires a run_id), and http(s) is
    rejected too. A private scheme is accepted and is never dereferenced.
    """
    return f"{SOURCE_SCHEME}://policy/{p.policy_id}"


def _exists(c: Any) -> bool:
    with contextlib.suppress(Exception):  # absent (or unreachable; create will then raise)
        c.get_registered_model(MODEL_NAME)
        return True
    return False


def _get_or_create_model(c: Any) -> None:
    """Get the registered model, creating it once. Tolerates a concurrent creator."""
    if _exists(c):
        return
    with _create_lock:
        if _exists(c):  # another thread may have created it
            return
        try:
            c.create_registered_model(MODEL_NAME)
        except Exception:  # noqa: BLE001 - lost a race with another process: it must exist now
            c.get_registered_model(MODEL_NAME)


def _set_alias_idempotent(c: Any, alias: str, version: str) -> None:
    """Point `alias` at `version`. A concurrent first write can lose on the alias primary key
    (a duplicate-key error server side); that is fine when the alias already holds our version."""
    try:
        c.set_registered_model_alias(MODEL_NAME, alias, version)
        return
    except Exception as e:  # noqa: BLE001 - verify below before giving up
        log.info("mlflow alias set conflicted: %s", type(e).__name__)
    with contextlib.suppress(Exception):
        if str(c.get_model_version_by_alias(MODEL_NAME, alias).version) == version:
            return  # the other writer set the same target
    c.set_registered_model_alias(MODEL_NAME, alias, version)  # a real failure raises here


class MlflowRegistryMirror:
    def __init__(self, tracking_uri: str, timeout_s: float = 5.0, attempts: int = 2) -> None:
        self._uri = tracking_uri
        self._timeout = timeout_s
        self._attempts = max(1, attempts)

    def _client(self) -> Any:
        import mlflow  # lazy: a missing or broken install must not break ingest
        from mlflow.tracking import MlflowClient

        mlflow.set_tracking_uri(self._uri)
        return MlflowClient(tracking_uri=self._uri)

    async def _run(self, fn: Any) -> Any:
        """Run a blocking registry call with a timeout; retry with backoff, then raise the last.

        Every call is idempotent (get-or-create, reuse by source, alias set), so a retry after a
        timeout cannot duplicate a version. Only the exception class is ever logged: its text may
        carry the server URL.
        """

        def serialised() -> Any:
            with _write_lock:  # a timed-out earlier attempt finishes before this one looks
                return fn()

        for n in range(self._attempts):
            try:
                return await asyncio.wait_for(
                    asyncio.get_running_loop().run_in_executor(_pool, serialised),
                    timeout=self._timeout,
                )
            except Exception as e:
                if n == self._attempts - 1:
                    raise
                log.info("mlflow call retry %d: %s", n + 1, type(e).__name__)
                await asyncio.sleep(min(RETRY_BASE_S * 2**n, RETRY_MAX_S))
        raise AssertionError("unreachable")  # pragma: no cover

    async def reachable(self) -> bool:
        """Cheap liveness probe for the resync timer: one read, one attempt, no retry, in the
        mirror pool. Does not take the write lock, so a hung write cannot hide recovery."""
        try:
            await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(
                    _pool, lambda: self._client().search_registered_models(max_results=1)
                ),
                timeout=self._timeout,
            )
        except Exception as e:  # noqa: BLE001 - any failure means not reachable yet
            log.info("mlflow probe failed: %s", type(e).__name__)
            return False
        return True

    async def register_candidate(self, policy: PipelinePolicy) -> str | None:
        def work() -> str:
            c = self._client()
            _get_or_create_model(c)
            source = source_for(policy)
            existing = c.search_model_versions(f"name='{MODEL_NAME}' and source_path='{source}'")
            if existing:  # retry of an earlier registration: reuse it, no duplicate version
                version = str(existing[0].version)
            else:
                version = str(
                    c.create_model_version(MODEL_NAME, source=source, tags=tags_for(policy)).version
                )
            _set_alias_idempotent(c, "candidate", version)
            return version

        try:
            return str(await self._run(work))
        except Exception as e:
            log.warning("mlflow register failed: %s", type(e).__name__)
            raise  # an outage propagates so the resync circuit trips (ADR-0014)

    async def _set_alias(self, alias: str, version: str | None) -> bool:
        """Set `alias` to `version`, or remove it when version is None. Raises on an outage."""

        def work() -> None:
            c = self._client()
            if version is None:
                c.delete_registered_model_alias(MODEL_NAME, alias)
            else:
                _set_alias_idempotent(c, alias, version)

        try:
            await self._run(work)
        except Exception as e:
            log.warning("mlflow alias failed: %s", type(e).__name__)
            raise  # an outage propagates so the resync circuit trips (ADR-0014)
        return True

    async def promote_champion(self, policy: PipelinePolicy) -> bool:
        version = policy.mlflow_model_version
        return version is not None and await self._set_alias("champion", version)

    async def repoint_candidate(self, policy: PipelinePolicy) -> bool:
        version = policy.mlflow_model_version
        return version is not None and await self._set_alias("candidate", version)

    async def set_rolled_back(
        self, policy: PipelinePolicy, previous: PipelinePolicy | None
    ) -> bool:
        """Point `champion` at the previous committed version.

        With no previous policy, or one without an MLflow version, this returns False
        (not synced; the outbox keeps retrying). The alias is never deleted on unknown history.
        """
        if previous is None or previous.mlflow_model_version is None:
            return False
        return await self._set_alias("champion", previous.mlflow_model_version)
