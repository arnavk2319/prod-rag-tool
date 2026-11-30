# ruff: noqa: E501
"""Chaos: idle queue poll (F-91) and idempotent MLflow registration (F-92); fakes only."""

from typing import Any

import pytest
from redis.exceptions import TimeoutError as RedisTimeoutError

from rag_platform.adapters import mlflow_mirror
from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror
from tests.unit.test_ingest_queue_worker import FakeRedis, _queue
from tests.unit.test_registry_mirror import policy


async def test_idle_blocking_read_timeout_is_an_empty_poll_not_an_error() -> None:
    class IdleTimeout(FakeRedis):
        async def xreadgroup(self, *a: Any, **k: Any) -> Any:
            raise RedisTimeoutError("Timeout reading from redis")

    q = _queue(IdleTimeout())
    assert await q.claim("w1", block_ms=5000) is None


class _FakeMlflowClient:
    """Just the registry calls the mirror makes; enforces MLflow's source and uniqueness rules."""

    def __init__(self) -> None:
        self.models: set[str] = set()
        self.versions: list[Any] = []
        self.aliases: dict[str, str] = {}
        self.create_model_calls = 0

    def get_registered_model(self, name: str) -> None:
        if name not in self.models:
            raise RuntimeError("RESOURCE_DOES_NOT_EXIST")

    def create_registered_model(self, name: str) -> None:
        self.create_model_calls += 1
        if name in self.models:
            raise RuntimeError("duplicate key registered_model_pk")
        self.models.add(name)

    def search_model_versions(self, flt: str) -> list[Any]:
        return [v for v in self.versions if f"source_path='{v.source}'" in flt]

    def create_model_version(self, name: str, source: str, tags: dict[str, str]) -> Any:
        if ":/" not in source and not source.startswith("/"):
            raise RuntimeError("Invalid model version source")
        v = type("V", (), {"version": str(len(self.versions) + 1), "source": source})()
        self.versions.append(v)
        return v

    def set_registered_model_alias(self, name: str, alias: str, version: str) -> None:
        self.aliases[alias] = version


async def test_register_candidate_uses_valid_source_and_is_idempotent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeMlflowClient()
    m = MlflowRegistryMirror("http://127.0.0.1:1")
    monkeypatch.setattr(m, "_client", lambda: fake)
    p = policy()
    assert await m.register_candidate(p) == "1"
    assert await m.register_candidate(p) == "1"  # retry: same version, no duplicate
    assert len(fake.versions) == 1 and fake.create_model_calls == 1
    assert fake.versions[0].source == mlflow_mirror.source_for(p)
    assert fake.aliases["candidate"] == "1"
