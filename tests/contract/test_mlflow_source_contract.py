"""Contract for what the MLflow mirror sends to a model registry.

The unit tests use a fake client, which accepted any source string, so a source MLflow 3.x
rejects went unnoticed. The offline test pins the format; the live test runs against a real
server when MLFLOW_CONTRACT_URI is set (a throwaway container, never a shared one).
"""

import asyncio
import contextlib
import os
import socket
import threading
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

import pytest

from rag_platform.adapters import mlflow_mirror
from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror, source_for
from rag_platform.domain.policy import PipelinePolicy, policy_hash
from tests.unit.test_policy_gate import draft

LIVE = os.environ.get("MLFLOW_CONTRACT_URI")


def policy(pid: str = "p-abc") -> PipelinePolicy:
    d = draft()
    return PipelinePolicy(
        **d.model_dump(),
        policy_id=pid,
        policy_hash=policy_hash(d),
        declared_by="t",
        declared_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


def test_source_uri_shape_is_one_mlflow_server_accepts() -> None:
    u = urlparse(source_for(policy()))
    # MLflow 3.x rejects mlflow-artifacts:/ (needs a run_id), http(s), and scheme-less paths.
    assert u.scheme == mlflow_mirror.SOURCE_SCHEME
    assert u.scheme not in {"mlflow-artifacts", "http", "https", "file", ""}
    assert u.netloc == "policy" and u.path == "/p-abc"


class RaceClient:
    """The model is absent for both callers' first check; the loser's create conflicts."""

    def __init__(self) -> None:
        self.created = 0
        self.exists = False
        self.gate = threading.Barrier(2, timeout=2)

    def get_registered_model(self, name: str) -> Any:
        if not self.exists:
            raise RuntimeError("RESOURCE_DOES_NOT_EXIST")
        return object()

    def create_registered_model(self, name: str) -> None:
        if self.exists:
            raise RuntimeError("RESOURCE_ALREADY_EXISTS")  # the other writer won
        self.exists = True
        self.created += 1


def test_get_or_create_tolerates_a_cross_process_race() -> None:
    c = RaceClient()
    orig = c.get_registered_model

    def get_then_lose(name: str) -> Any:
        try:
            return orig(name)
        finally:
            c.exists = True  # another process creates it right after our check

    c.get_registered_model = get_then_lose  # type: ignore[method-assign]
    mlflow_mirror._get_or_create_model(c)  # must not raise
    assert c.exists


def test_get_or_create_creates_once_across_threads() -> None:
    c = RaceClient()
    errs: list[BaseException] = []

    def go() -> None:
        try:
            mlflow_mirror._get_or_create_model(c)
        except BaseException as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=go) for _ in range(8)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs and c.created == 1


@pytest.mark.integration
@pytest.mark.skipif(not LIVE, reason="set MLFLOW_CONTRACT_URI to a throwaway MLflow server")
async def test_real_server_accepts_registration_idempotently_and_survives_a_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = MlflowRegistryMirror(LIVE or "", timeout_s=30)
    p = policy(f"p-{os.getpid()}")
    first = await m.register_candidate(p)
    assert first is not None  # None means the server rejected the source
    assert await m.register_candidate(p) == first  # retry reuses the version
    # first registration of a fresh model name from two writers at once
    monkeypatch.setattr(mlflow_mirror, "MODEL_NAME", f"rag-index-policy-race-{os.getpid()}")
    a, b = await asyncio.gather(m.register_candidate(p), m.register_candidate(p))
    assert a is not None and b is not None


class StallingProxy:
    """TCP forwarder that holds every connection until `release` is set, then pipes through."""

    def __init__(self, upstream: tuple[str, int]) -> None:
        self.upstream = upstream
        self.release = threading.Event()
        self.srv = socket.create_server(("127.0.0.1", 0))
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn: socket.socket) -> None:
        self.release.wait()
        up = socket.create_connection(self.upstream)

        def pipe(a: socket.socket, b: socket.socket) -> None:
            try:
                while data := a.recv(65536):
                    b.sendall(data)
            except OSError:
                pass
            finally:
                for x in (a, b):
                    with contextlib.suppress(OSError):
                        x.shutdown(socket.SHUT_RDWR)

        threading.Thread(target=pipe, args=(up, conn), daemon=True).start()
        pipe(conn, up)

    def close(self) -> None:
        self.release.set()
        self.srv.close()


@pytest.mark.integration
@pytest.mark.skipif(not LIVE, reason="set MLFLOW_CONTRACT_URI to a throwaway MLflow server")
async def test_real_server_slow_then_recovered_registers_on_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3-2: the first call stalls past the timeout; a later attempt succeeds, no duplicate."""
    u = urlparse(LIVE or "")
    proxy = StallingProxy((u.hostname or "127.0.0.1", u.port or 80))
    monkeypatch.setattr(mlflow_mirror, "RETRY_BASE_S", 0.2)
    monkeypatch.setattr(mlflow_mirror, "MODEL_NAME", f"rag-index-policy-slow-{os.getpid()}")
    try:
        warm = MlflowRegistryMirror(LIVE or "", timeout_s=60)
        assert await warm.register_candidate(policy(f"p-warm-{os.getpid()}")) is not None
        threading.Timer(4.0, proxy.release.set).start()  # stalls past the first timeout
        m = MlflowRegistryMirror(f"http://127.0.0.1:{proxy.port}", timeout_s=3, attempts=8)
        p = policy(f"p-slow-{os.getpid()}")
        t0 = time.monotonic()
        version = await m.register_candidate(p)
        assert version is not None, "the retry did not recover"
        assert time.monotonic() - t0 > 3  # the first attempt really timed out
        direct = MlflowRegistryMirror(LIVE or "", timeout_s=30)
        assert await direct.register_candidate(p) == version  # still exactly one version
    finally:
        proxy.close()


@pytest.mark.integration
@pytest.mark.skipif(not LIVE, reason="set MLFLOW_CONTRACT_URI to a throwaway MLflow server")
async def test_real_server_unsynced_version_becomes_synced_after_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """R3-2 end to end: a committed version stays unsynced while the server stalls, then the
    re-sync pass (the worker's outbox runner) marks it synced once the server answers."""
    from rag_platform.services.policy_gate import sync_pending
    from tests.unit.test_policy_gate import OK, make

    u = urlparse(LIVE or "")
    proxy = StallingProxy((u.hostname or "127.0.0.1", u.port or 80))
    monkeypatch.setattr(mlflow_mirror, "RETRY_BASE_S", 0.1)
    monkeypatch.setattr(mlflow_mirror, "MODEL_NAME", f"rag-index-policy-sync-{os.getpid()}")
    gate, repo, _, _ = make()
    stalled = MlflowRegistryMirror(f"http://127.0.0.1:{proxy.port}", timeout_s=1, attempts=1)
    monkeypatch.setattr(gate, "_mirror", stalled)
    try:
        p = await gate.declare(draft(), declared_by="t")
        await gate.verify(p.policy_id, OK)
        await gate.mark_indexed(p.policy_id)
        await gate.mark_committed(p.policy_id)  # mirror call times out
        assert [r.policy_id for r in await repo.list_unsynced(10)] == [p.policy_id]
        assert await sync_pending(repo, stalled, 10) == 0  # still stalled
        proxy.release.set()
        healthy = MlflowRegistryMirror(f"http://127.0.0.1:{proxy.port}", timeout_s=60)
        assert await sync_pending(repo, healthy, 10) == 1
        assert await repo.list_unsynced(10) == []
    finally:
        proxy.close()


@pytest.mark.integration
@pytest.mark.skipif(not LIVE, reason="set MLFLOW_CONTRACT_URI to a throwaway MLflow server")
async def test_real_server_concurrent_first_alias_writes_all_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Many writers set the same alias on a fresh model at once (R3-7): none may fail."""
    monkeypatch.setattr(mlflow_mirror, "MODEL_NAME", f"rag-index-policy-alias-{os.getpid()}")
    m = MlflowRegistryMirror(LIVE or "", timeout_s=60)
    p = policy(f"p-alias-{os.getpid()}")
    version = await m.register_candidate(p)
    assert version is not None
    mirrors = [MlflowRegistryMirror(LIVE or "", timeout_s=60) for _ in range(8)]
    done = await asyncio.gather(
        *[
            x.promote_champion(p.model_copy(update={"mlflow_model_version": version}))
            for x in mirrors
        ]
    )
    assert all(done)
