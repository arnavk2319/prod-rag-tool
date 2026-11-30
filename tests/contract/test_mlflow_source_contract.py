"""Contract for what the MLflow mirror sends to a model registry.

The unit tests use a fake client, which accepted any source string, so a source MLflow 3.x
rejects went unnoticed. The offline test pins the format; the live test runs against a real
server when MLFLOW_CONTRACT_URI is set (a throwaway container, never a shared one).
"""

import asyncio
import os
import threading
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
