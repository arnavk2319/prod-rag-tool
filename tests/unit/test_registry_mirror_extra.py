"""T-045 adversarial: MlflowRegistryMirror against a stub mlflow module (no network)."""

import asyncio
import subprocess
import sys
import time
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from rag_platform.adapters.mlflow_mirror import MODEL_NAME, MlflowRegistryMirror
from rag_platform.domain.policy import PipelinePolicy, policy_hash
from tests.unit.test_policy_gate import draft

ROOT = Path(__file__).resolve().parents[2]


class StubClient:
    log: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
    aliases: dict[str, str] = {}
    n = 0
    by_source: dict[str, str] = {}
    fail: str | None = None
    sleep = 0.0

    def __init__(self, tracking_uri: str | None = None) -> None:
        pass

    def _go(self, name: str, *a: Any, **k: Any) -> None:
        StubClient.log.append((name, a, k))
        if StubClient.sleep:
            time.sleep(StubClient.sleep)
        if StubClient.fail == name or StubClient.fail == "*":
            raise RuntimeError("stub failure with secret")

    def get_registered_model(self, name: str) -> None:
        self._go("get_registered_model", name)

    def search_model_versions(self, flt: str) -> list[Any]:
        self._go("search_model_versions", flt)
        return [
            types.SimpleNamespace(version=v) for k, v in StubClient.by_source.items() if k in flt
        ]

    def create_registered_model(self, name: str) -> None:
        self._go("create_registered_model", name)

    def create_model_version(self, name: str, source: str, tags: dict[str, str]) -> Any:
        self._go("create_model_version", name, source=source, tags=tags)
        StubClient.n += 1
        StubClient.by_source[source] = str(StubClient.n)
        return types.SimpleNamespace(version=str(StubClient.n))

    def set_registered_model_alias(self, name: str, alias: str, version: str) -> None:
        self._go("set_registered_model_alias", name, alias, version)
        StubClient.aliases[alias] = version

    def get_model_version_by_alias(self, name: str, alias: str) -> Any:
        self._go("get_model_version_by_alias", name, alias)
        return types.SimpleNamespace(version=StubClient.aliases[alias])

    def delete_registered_model_alias(self, name: str, alias: str) -> None:
        self._go("delete_registered_model_alias", name, alias)
        StubClient.aliases.pop(alias, None)


@pytest.fixture
def stub(monkeypatch: pytest.MonkeyPatch) -> type[StubClient]:
    StubClient.log, StubClient.aliases = [], {}
    StubClient.n, StubClient.fail, StubClient.sleep = 0, None, 0.0
    StubClient.by_source = {}
    monkeypatch.setattr("rag_platform.adapters.mlflow_mirror.RETRY_BASE_S", 0.0)
    ml = types.ModuleType("mlflow")
    ml.set_tracking_uri = lambda uri: None  # type: ignore[attr-defined]
    tr = types.ModuleType("mlflow.tracking")
    tr.MlflowClient = StubClient  # type: ignore[attr-defined]
    ml.tracking = tr  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "mlflow", ml)
    monkeypatch.setitem(sys.modules, "mlflow.tracking", tr)
    return StubClient


def pol(pid: str = "p1", version: str | None = None, **kw: Any) -> PipelinePolicy:
    d = draft(**kw)
    return PipelinePolicy(
        **d.model_dump(),
        policy_id=pid,
        policy_hash=policy_hash(d),
        declared_by="t",
        declared_at=datetime(2026, 1, 1, tzinfo=UTC),
        mlflow_model_version=version,
    )


def test_importing_adapter_does_not_import_mlflow() -> None:
    code = (
        "import sys;import rag_platform.adapters.mlflow_mirror;"
        "assert 'mlflow' not in sys.modules, 'mlflow imported eagerly'"
    )
    r = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        cwd=ROOT,
        env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"},
    )
    assert r.returncode == 0, r.stderr


async def test_register_candidate_model_name_tags_alias(stub: type[StubClient]) -> None:
    p = pol(change_reason="why")
    v = await MlflowRegistryMirror("http://x").register_candidate(p)
    assert v == "1"
    cmv = [e for e in stub.log if e[0] == "create_model_version"][0]
    assert cmv[1][0] == MODEL_NAME == "rag-index-policy"
    assert cmv[2]["tags"] == {
        "policy_hash": p.policy_hash,
        "change_kind": "corpus_only",
        "embedder": "emb-1@1",
        "chunker_version": "c1",
        "index_version": "v1",
        "reason": "why",
    }
    assert stub.aliases == {"candidate": "1"}


async def test_promote_champion_sets_alias(stub: type[StubClient]) -> None:
    assert await MlflowRegistryMirror("u").promote_champion(pol(version="3")) is True
    assert stub.aliases == {"champion": "3"}
    assert stub.log[-1] == ("set_registered_model_alias", (MODEL_NAME, "champion", "3"), {})


async def test_promote_without_version_is_false_and_no_calls(stub: type[StubClient]) -> None:
    assert await MlflowRegistryMirror("u").promote_champion(pol()) is False
    assert stub.log == []


@pytest.mark.parametrize("op", ["register", "promote", "rollback"])
@pytest.mark.parametrize("fail", ["*", "create_model_version", "set_registered_model_alias"])
async def test_exceptions_in_calls_raise_for_the_resync_circuit(
    stub: type[StubClient], op: str, fail: str
) -> None:
    if op != "register" and fail == "create_model_version":
        pytest.skip("not on this call path")
    stub.fail = fail
    m = MlflowRegistryMirror("u")
    p = pol(version="2")
    if op == "register":
        with pytest.raises(RuntimeError):
            await m.register_candidate(p)
    elif op == "promote":
        with pytest.raises(RuntimeError):
            await m.promote_champion(p)
    else:
        stub.fail = "*"
        assert await m.set_rolled_back(p, None) is False


async def test_register_existing_model_error_is_tolerated(stub: type[StubClient]) -> None:
    stub.fail = "create_registered_model"
    assert await MlflowRegistryMirror("u").register_candidate(pol()) == "1"


@pytest.mark.parametrize("exc", [ImportError, ModuleNotFoundError, OSError])
async def test_import_failure_raises_for_the_resync_circuit(
    monkeypatch: pytest.MonkeyPatch, exc: type[Exception]
) -> None:
    import builtins

    real = builtins.__import__

    def fake(name: str, *a: Any, **k: Any) -> Any:
        if name.startswith("mlflow"):
            raise exc("nope")
        return real(name, *a, **k)

    monkeypatch.delitem(sys.modules, "mlflow", raising=False)
    monkeypatch.delitem(sys.modules, "mlflow.tracking", raising=False)
    monkeypatch.setattr(builtins, "__import__", fake)
    m = MlflowRegistryMirror("u")
    with pytest.raises(exc):
        await m.register_candidate(pol())
    with pytest.raises(exc):
        await m.promote_champion(pol(version="1"))
    assert await m.set_rolled_back(pol(version="1"), None) is False  # deterministic no


async def test_timeout_raises_quickly(stub: type[StubClient]) -> None:
    stub.sleep = 0.5
    m = MlflowRegistryMirror("u", timeout_s=0.05)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        await m.register_candidate(pol())
    with pytest.raises(TimeoutError):
        await m.promote_champion(pol(version="1"))
    assert time.monotonic() - t0 < 0.4


async def test_rollback_without_version_is_false(stub: type[StubClient]) -> None:
    assert await MlflowRegistryMirror("u").set_rolled_back(pol(), None) is False


async def test_rollback_restores_previous_champion_mlflow(stub: type[StubClient]) -> None:
    m = MlflowRegistryMirror("u")
    p1, p2 = pol("p1", "1"), pol("p2", "2", index_version="v2", parent_policy_id="p1")
    await m.promote_champion(p1)
    await m.promote_champion(p2)
    await m.set_rolled_back(p2, p1)
    assert stub.aliases.get("champion") == "1"


async def test_rollback_restores_previous_champion_via_gate() -> None:
    from rag_platform.services.policy_gate import sync_pending
    from tests.unit.test_policy_gate import OK, make

    gate, repo, mirror, _ = make()
    ids = []
    for i in (1, 2):
        parent = ids[0] if ids else None
        p = await gate.declare(
            draft(index_version=f"v{i}", ingest_run_id=f"r{i}", parent_policy_id=parent),
            declared_by="t",
        )
        await gate.verify(p.policy_id, OK)
        await gate.mark_indexed(p.policy_id)
        await gate.mark_committed(p.policy_id)
        ids.append(p.policy_id)
    await gate.mark_rolled_back(ids[1])
    await sync_pending(repo, mirror)  # aliases are reconciled by the timer, not the job (ADR-0014)
    assert mirror.aliases.get("champion") == mirror.versions[ids[0]]


async def test_concurrent_register_calls_do_not_deadlock(stub: type[StubClient]) -> None:
    m = MlflowRegistryMirror("u")
    res = await asyncio.gather(*[m.register_candidate(pol(f"p{i}")) for i in range(5)])
    assert sorted(res) == ["1", "2", "3", "4", "5"]


async def test_timeout_then_recovery_registers_on_a_later_attempt(
    stub: type[StubClient],
) -> None:
    stub.sleep = 0.3  # the first attempt times out; the server then recovers
    m = MlflowRegistryMirror("u", timeout_s=0.2, attempts=3)

    async def recover() -> None:
        await asyncio.sleep(0.1)
        stub.sleep = 0.0

    asyncio.get_running_loop().create_task(recover())  # noqa: RUF006
    assert await m.register_candidate(pol()) == "1"
    assert stub.aliases == {"candidate": "1"}
    assert len([e for e in stub.log if e[0] == "create_model_version"]) == 1


async def test_attempts_are_bounded(stub: type[StubClient]) -> None:
    stub.fail = "search_model_versions"
    m = MlflowRegistryMirror("u", attempts=3)
    with pytest.raises(RuntimeError):
        await m.register_candidate(pol())
    assert len([e for e in stub.log if e[0] == "search_model_versions"]) == 3


async def test_retry_logs_class_name_only(
    stub: type[StubClient], caplog: pytest.LogCaptureFixture
) -> None:
    stub.fail = "*"
    caplog.set_level("DEBUG")
    with pytest.raises(RuntimeError):
        await MlflowRegistryMirror("u", attempts=2).register_candidate(pol())
    assert "RuntimeError" in caplog.text
    assert "secret" not in caplog.text


async def test_resync_loop_syncs_a_version_that_timed_out_earlier() -> None:
    from rag_platform.worker.resync import resync_loop
    from tests.unit.test_policy_gate import OK, make

    gate, repo, mirror, _ = make()
    mirror.down = True  # the commit-time mirror call fails
    p = await gate.declare(draft(), declared_by="t")
    await gate.verify(p.policy_id, OK)
    await gate.mark_indexed(p.policy_id)
    await gate.mark_committed(p.policy_id)
    assert [r.policy_id for r in await repo.list_unsynced(10)] == [p.policy_id]
    mirror.down = False
    stop = asyncio.Event()
    task = asyncio.create_task(resync_loop(repo, mirror, stop, interval_s=0.05))
    await asyncio.sleep(0.2)
    stop.set()
    await task
    assert await repo.list_unsynced(10) == []
    assert mirror.aliases.get("champion") == mirror.versions[p.policy_id]


async def test_resync_loop_disabled_at_zero_and_never_raises() -> None:
    from rag_platform.worker.resync import resync_loop

    class Broken:
        async def list_unsynced(self, limit: int) -> list[Any]:
            raise RuntimeError("db down")

    stop = asyncio.Event()
    await resync_loop(Broken(), object(), stop, interval_s=0)  # type: ignore[arg-type]
    task = asyncio.create_task(resync_loop(Broken(), object(), stop, interval_s=0.01))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    stop.set()
    await task


def test_mlflow_knob_defaults_are_safe() -> None:
    from rag_platform.ingest_settings import IngestSettings

    s = IngestSettings(_env_file=None)  # type: ignore[call-arg]
    assert (s.mlflow_timeout_s, s.mlflow_attempts, s.mlflow_resync_interval_s) == (5.0, 2, 60.0)


async def test_alias_duplicate_key_on_same_target_is_idempotent(
    stub: type[StubClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}
    orig = StubClient.set_registered_model_alias

    def lose_race(self: StubClient, name: str, alias: str, version: str) -> None:
        calls["n"] += 1
        StubClient.aliases[alias] = version  # the other writer won with the same target
        raise RuntimeError("duplicate key value violates registered_model_alias_pk")

    monkeypatch.setattr(StubClient, "set_registered_model_alias", lose_race)
    assert await MlflowRegistryMirror("u").promote_champion(pol(version="4")) is True
    assert calls["n"] == 1
    monkeypatch.setattr(StubClient, "set_registered_model_alias", orig)


async def test_alias_conflict_with_other_target_is_retried_once(
    stub: type[StubClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    stub.aliases["champion"] = "1"
    orig = StubClient.set_registered_model_alias
    calls = {"n": 0}

    def flaky(self: StubClient, name: str, alias: str, version: str) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("duplicate key")
        orig(self, name, alias, version)

    monkeypatch.setattr(StubClient, "set_registered_model_alias", flaky)
    assert await MlflowRegistryMirror("u").promote_champion(pol(version="2")) is True
    assert stub.aliases["champion"] == "2"
