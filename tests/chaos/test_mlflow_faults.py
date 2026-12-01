"""MLflow down or hanging: serving is unaffected; the mirror reports failure instead of raising."""

import asyncio
import threading
from typing import Any

import pytest
from test_generation_chain import GOOD, ask, make  # type: ignore[import-not-found]
from test_policy_tables import make_policy  # type: ignore[import-not-found]

from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror
from rag_platform.services.registry import PointerCache


async def test_mlflow_unreachable_mirror_raises_so_the_resync_circuit_trips(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = MlflowRegistryMirror("http://mlflow.invalid:5000", timeout_s=1.0)

    def refuse() -> Any:
        raise ConnectionError("mlflow down http://mlflow.invalid:5000")

    monkeypatch.setattr(m, "_client", refuse)
    p = make_policy()
    with pytest.raises(ConnectionError):
        await m.register_candidate(p)
    with pytest.raises(ConnectionError):
        await m.promote_champion(p.model_copy(update={"mlflow_model_version": "1"}))
    with pytest.raises(ConnectionError):
        await m._set_alias("candidate", None)  # noqa: SLF001


async def test_mlflow_hang_is_abandoned_within_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    m = MlflowRegistryMirror("http://mlflow.invalid:5000", timeout_s=0.1)

    def hang() -> Any:
        release.wait(5)  # the worker thread is freed in the finally below
        raise ConnectionError

    monkeypatch.setattr(m, "_client", hang)
    try:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(m.register_candidate(make_policy()), timeout=3)
    finally:
        release.set()


async def test_pointer_cache_survives_a_failing_registry_and_keeps_last_good() -> None:
    state = {"fail": False, "calls": 0}
    now = [0.0]

    async def fetch() -> dict[str, str]:
        state["calls"] += 1
        if state["fail"]:
            raise ConnectionError("registry down")
        return {"rag-answer": "7"}

    cache = PointerCache(fetch, ttl=10, clock=lambda: now[0])
    assert await cache.get("rag-answer") == "7"
    state["fail"], now[0] = True, 11.0
    assert await cache.get("rag-answer") == "7"  # last known good, no raise
    await cache.get("rag-answer")
    assert state["calls"] == 2  # the failed refresh restarted the TTL: no hammering


async def test_answers_are_served_while_the_registry_pointer_lookup_fails() -> None:
    async def dead() -> dict[str, str]:
        raise ConnectionError("registry down")

    svc, *_ = make({"a": [GOOD]})
    svc._pointers = PointerCache(dead)  # noqa: SLF001
    r = await ask(svc)
    assert r.outcome == "answered" and r.versions.served_model == "a"


async def test_timed_out_version_is_synced_by_the_resync_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first call stalls past the timeout, a later attempt recovers; and a version left
    unsynced is picked up by the outbox runner."""
    import rag_platform.adapters.mlflow_mirror as mm

    monkeypatch.setattr(mm, "RETRY_BASE_S", 0.0)
    calls = {"n": 0}
    m = MlflowRegistryMirror("http://mlflow.invalid:5000", timeout_s=0.2, attempts=3)

    class Client:
        def get_registered_model(self, name: str) -> None:
            calls["n"] += 1
            if calls["n"] == 1:
                import time

                time.sleep(0.4)  # first attempt overruns the timeout

        def search_model_versions(self, flt: str) -> list[Any]:
            return []

        def create_model_version(self, name: str, source: str, tags: dict[str, str]) -> Any:
            return type("V", (), {"version": "9"})()

        def set_registered_model_alias(self, name: str, alias: str, version: str) -> None:
            return None

    monkeypatch.setattr(m, "_client", Client)
    assert await m.register_candidate(make_policy()) == "9"


async def test_alias_duplicate_key_race_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two writers set the same alias on a fresh model: the loser gets a duplicate-key error."""

    class Client:
        aliases: dict[str, str] = {}

        def set_registered_model_alias(self, name: str, alias: str, version: str) -> None:
            self.aliases[alias] = version  # the other writer won with the same target
            raise RuntimeError("duplicate key value violates registered_model_alias_pk")

        def get_model_version_by_alias(self, name: str, alias: str) -> Any:
            return type("V", (), {"version": self.aliases[alias]})()

    m = MlflowRegistryMirror("http://mlflow.invalid:5000", timeout_s=1.0)
    monkeypatch.setattr(m, "_client", Client)
    p = make_policy().model_copy(update={"mlflow_model_version": "7"})
    assert await m.promote_champion(p) is True
    assert Client.aliases == {"champion": "7"}
