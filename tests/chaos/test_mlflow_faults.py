"""MLflow down or hanging: serving is unaffected; the mirror reports failure instead of raising."""

import asyncio
import threading
from typing import Any

import pytest
from test_generation_chain import GOOD, ask, make  # type: ignore[import-not-found]
from test_policy_tables import make_policy  # type: ignore[import-not-found]

from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror
from rag_platform.services.registry import PointerCache


async def test_mlflow_unreachable_mirror_returns_failure_not_exception(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    m = MlflowRegistryMirror("http://mlflow.invalid:5000", timeout_s=1.0)

    def refuse() -> Any:
        raise ConnectionError("mlflow down http://mlflow.invalid:5000")

    monkeypatch.setattr(m, "_client", refuse)
    p = make_policy()
    assert await m.register_candidate(p) is None
    assert await m.promote_champion(p.model_copy(update={"mlflow_model_version": "1"})) is False
    assert await m._set_alias("candidate", None) is False  # noqa: SLF001


async def test_mlflow_hang_is_abandoned_within_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    release = threading.Event()
    m = MlflowRegistryMirror("http://mlflow.invalid:5000", timeout_s=0.1)

    def hang() -> Any:
        release.wait(5)  # the worker thread is freed in the finally below
        raise ConnectionError

    monkeypatch.setattr(m, "_client", hang)
    try:
        assert await asyncio.wait_for(m.register_candidate(make_policy()), timeout=3) is None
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
