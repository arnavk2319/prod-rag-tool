"""MLflow outage stays off the job path (ADR-0014): fakes only, no network."""

import asyncio
import time
from typing import Any

from rag_platform.adapters.fakes import FakeAuditLog, FakeClock
from rag_platform.adapters.policy_fakes import FakePolicyRepository, FakeRegistryMirror
from rag_platform.services.policy_gate import PolicyGate, sync_cycle, sync_pending
from rag_platform.worker.resync import resync_loop
from tests.unit.test_policy_gate import OK, draft


class HangingMirror(FakeRegistryMirror):
    """Every call blocks far past the test bound, like a registry that never answers."""

    def __init__(self) -> None:
        super().__init__()
        self.awaited = 0

    async def register_candidate(self, policy: Any) -> str | None:
        self.awaited += 1
        await asyncio.sleep(3600)
        return None


class SlowMirror(FakeRegistryMirror):
    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay

    async def register_candidate(self, policy: Any) -> str | None:
        await asyncio.sleep(self.delay)
        return await super().register_candidate(policy)


class CountingDown(FakeRegistryMirror):
    def __init__(self) -> None:
        super().__init__(down=True)
        self.calls = 0

    async def register_candidate(self, policy: Any) -> str | None:
        self.calls += 1
        if self.down:
            raise ConnectionError("down")
        return await super().register_candidate(policy)


def _gate(mirror: Any) -> tuple[PolicyGate, FakePolicyRepository]:
    repo = FakePolicyRepository()
    return PolicyGate(repo, FakeAuditLog(), FakeClock(), mirror, None), repo


async def _lifecycle(gate: PolicyGate, n: int = 1) -> list[str]:
    ids = []
    for i in range(n):
        p = await gate.declare(draft(index_version=f"v{i}", ingest_run_id=f"r{i}"), declared_by="t")
        await gate.verify(p.policy_id, OK)
        await gate.mark_indexed(p.policy_id)
        await gate.mark_committed(p.policy_id)
        ids.append(p.policy_id)
    return ids


async def test_mlflow_outage_job_path_completes_without_awaiting_the_mirror() -> None:
    mirror = HangingMirror()
    gate, repo = _gate(mirror)
    t0 = time.monotonic()
    ids = await asyncio.wait_for(_lifecycle(gate, 3), timeout=2)
    assert time.monotonic() - t0 < 2
    assert mirror.awaited == 0  # the job finished before any register attempt was awaited
    assert [p.policy_id for p in await repo.list_unsynced(10)] == ids  # outbox holds them


async def test_mlflow_outage_rollback_does_not_touch_the_mirror() -> None:
    mirror = HangingMirror()
    gate, repo = _gate(mirror)
    (pid,) = await _lifecycle(gate)
    await asyncio.wait_for(gate.mark_rolled_back(pid), timeout=2)
    assert mirror.awaited == 0 and not (await repo.get(pid)).mlflow_synced  # type: ignore[union-attr]


async def test_mlflow_outage_budget_deadline_stops_cycle_and_resumes() -> None:
    mirror = SlowMirror(0.05)
    gate, repo = _gate(mirror)
    await _lifecycle(gate, 5)
    first = await sync_cycle(repo, mirror, 50, budget_s=0.08)
    assert 1 <= first.synced < 5 and not first.failed
    assert await sync_pending(repo, mirror, 50) == 5 - first.synced
    assert await repo.list_unsynced(10) == []


async def test_mlflow_outage_circuit_stops_cycle_after_first_failure() -> None:
    mirror = CountingDown()
    gate, repo = _gate(mirror)
    await _lifecycle(gate, 4)
    res = await sync_cycle(repo, mirror, 50)
    assert res.failed and res.synced == 0 and mirror.calls == 1


async def test_mlflow_outage_loop_backs_off_then_resets_and_catches_up(
    monkeypatch: Any,
) -> None:
    mirror = CountingDown()
    gate, repo = _gate(mirror)
    ids = await _lifecycle(gate, 3)
    delays: list[float] = []
    ticked = asyncio.Event()
    real_wait_for = asyncio.wait_for

    async def spy(aw: Any, **kw: Any) -> Any:
        delays.append(kw["timeout"])
        ticked.set()
        await asyncio.sleep(0)
        return await real_wait_for(aw, timeout=0.001)

    monkeypatch.setattr("rag_platform.worker.resync.asyncio.wait_for", spy)
    stop = asyncio.Event()
    task = asyncio.create_task(resync_loop(repo, mirror, stop, interval_s=1.0, budget_s=5))
    async with asyncio.timeout(5):
        while len(delays) < 5:
            ticked.clear()
            await ticked.wait()
    assert delays[:5] == [2.0, 4.0, 8.0, 8.0, 8.0]  # doubles, capped at 8x the interval
    mirror.down = False  # MLflow recovers
    n = len(delays)
    async with asyncio.timeout(5):
        while len(delays) < n + 2:
            ticked.clear()
            await ticked.wait()
    stop.set()
    await task
    assert delays[-1] == 1.0  # reset to the base interval on success
    for i in ids:
        assert (await repo.get(i)).mlflow_synced  # type: ignore[union-attr]
    assert mirror.aliases["champion"] == mirror.versions[ids[-1]]  # committed order kept
    assert sorted(mirror.versions.values()) == ["1", "2", "3"]  # one version per policy


async def test_mlflow_outage_overlapping_cycles_do_not_duplicate_versions() -> None:
    mirror = SlowMirror(0.01)
    gate, repo = _gate(mirror)
    ids = await _lifecycle(gate, 2)
    await asyncio.gather(sync_pending(repo, mirror), sync_pending(repo, mirror))
    assert len(mirror.versions) == 2 and set(mirror.versions) == set(ids)


def test_mlflow_outage_budget_setting_default_and_bounds() -> None:
    import pytest
    from pydantic import ValidationError

    from rag_platform.ingest_settings import IngestSettings

    assert IngestSettings(_env_file=None).mlflow_resync_budget_s == 30.0  # type: ignore[call-arg]
    for bad in (0, 601):
        with pytest.raises(ValidationError):
            IngestSettings(_env_file=None, mlflow_resync_budget_s=bad)  # type: ignore[call-arg]


class RaisingMirror(FakeRegistryMirror):
    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    async def register_candidate(self, policy: Any) -> str | None:
        self.calls += 1
        raise ConnectionError("down")


async def test_mlflow_outage_exception_trips_circuit_but_deterministic_false_does_not() -> None:
    mirror = RaisingMirror()
    gate, repo = _gate(mirror)
    await _lifecycle(gate, 3)
    res = await sync_cycle(repo, mirror, 50)
    assert res.failed and mirror.calls == 1  # an exception is an outage: stop

    # a deterministic no (rolled back, no previous) must not block newer policies
    ok = FakeRegistryMirror()
    gate2, repo2 = _gate(ok)
    first, second = await _lifecycle(gate2, 2)
    await gate2.mark_rolled_back(first)
    res = await sync_cycle(repo2, ok, 50)
    assert not res.failed and res.synced == 1
    assert (await repo2.get(second)).mlflow_synced  # type: ignore[union-attr]
    assert not (await repo2.get(first)).mlflow_synced  # type: ignore[union-attr]


async def test_mlflow_outage_real_mirror_class_trips_circuit_and_backs_off(
    monkeypatch: Any,
) -> None:
    """The real MlflowRegistryMirror against an unreachable client: one call per cycle, the
    cycle reports failed, and the loop's sleep doubles."""
    from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror

    real = MlflowRegistryMirror("http://mlflow.invalid:5000", timeout_s=0.5, attempts=1)
    calls = 0

    def refuse() -> Any:
        nonlocal calls
        calls += 1
        raise ConnectionError("unreachable")

    monkeypatch.setattr(real, "_client", refuse)
    monkeypatch.setattr(real, "reachable", None)  # plain backoff; the probe path has its own test
    gate, repo = _gate(FakeRegistryMirror())  # the job path never uses the mirror
    await _lifecycle(gate, 3)
    res = await sync_cycle(repo, real, 50)
    assert res.failed and res.synced == 0 and calls == 1  # circuit: one call, not three

    delays: list[float] = []
    stop = asyncio.Event()
    real_wait_for = asyncio.wait_for

    async def spy(aw: Any, **kw: Any) -> Any:
        if kw["timeout"] == 0.5:  # the mirror's own call timeout (same asyncio module)
            return await real_wait_for(aw, **kw)
        delays.append(kw["timeout"])
        if len(delays) == 3:
            stop.set()
        return await real_wait_for(aw, timeout=0.001)

    monkeypatch.setattr("rag_platform.worker.resync.asyncio.wait_for", spy)
    await resync_loop(repo, real, stop, interval_s=1.0, budget_s=5)
    assert delays == [2.0, 4.0, 8.0]


class ProbedMirror(CountingDown):
    """Down until the virtual clock reaches `up_at`; records probes and cycle start times."""

    def __init__(self, now: list[float], up_at: float) -> None:
        super().__init__()
        self.now, self.up_at = now, up_at
        self.probes: list[float] = []
        self.cycles: list[float] = []

    async def reachable(self) -> bool:
        self.probes.append(self.now[0])
        return self.now[0] >= self.up_at

    async def register_candidate(self, policy: Any) -> str | None:
        self.down = self.now[0] < self.up_at
        self.cycles.append(self.now[0])
        return await super().register_candidate(policy)


async def test_resync_probe_resets_backoff_so_catch_up_starts_within_one_interval(
    monkeypatch: Any,
) -> None:
    now = [0.0]  # fake clock: only the loop's sleeps advance it
    mirror = ProbedMirror(now, up_at=100.5)
    gate, repo = _gate(mirror)
    ids = await _lifecycle(gate, 2)
    sleeps: list[float] = []
    ticked = asyncio.Event()
    real_wait_for = asyncio.wait_for

    async def spy(aw: Any, **kw: Any) -> Any:
        sleeps.append(kw["timeout"])
        now[0] += kw["timeout"]
        ticked.set()
        await asyncio.sleep(0)
        return await real_wait_for(aw, timeout=0.001)

    monkeypatch.setattr("rag_platform.worker.resync.asyncio.wait_for", spy)
    stop = asyncio.Event()
    task = asyncio.create_task(resync_loop(repo, mirror, stop, interval_s=10.0, budget_s=5))
    async with asyncio.timeout(5):
        while await repo.list_unsynced(50):
            ticked.clear()
            await ticked.wait()
    stop.set()
    await task
    assert max(sleeps) <= 10.0 and min(sleeps) > 0  # probed every base interval, no tight loop
    outage_cycles = [t for t in mirror.cycles if t < mirror.up_at]
    assert len(outage_cycles) < len(mirror.probes) + 2  # backed off: probes, not cycles
    gaps = [b - a for a, b in zip(mirror.probes, mirror.probes[1:], strict=False)]
    assert mirror.probes and all(g >= 10.0 for g in gaps)
    first_up = mirror.cycles[-len(ids)]  # first cycle after recovery
    assert 0 < first_up - mirror.up_at <= 10.0  # started within one base interval of recovery
    assert len(outage_cycles) <= 4  # still backed off during the outage (not every interval)
    assert sorted(mirror.versions.values()) == ["1", "2"]


async def test_resync_probe_failure_or_error_keeps_backing_off() -> None:
    from rag_platform.worker.resync import _probe

    class Boom(FakeRegistryMirror):
        async def reachable(self) -> bool:
            raise ConnectionError("down")

    assert await _probe(Boom()) is False
    assert await _probe(FakeRegistryMirror()) is False  # no probe offered


async def test_real_mirror_reachable_is_false_on_error_and_true_on_read(monkeypatch: Any) -> None:
    from rag_platform.adapters.mlflow_mirror import MlflowRegistryMirror

    real = MlflowRegistryMirror("http://mlflow.invalid:5000", timeout_s=0.5, attempts=1)

    class Ok:
        def search_registered_models(self, max_results: int) -> list[Any]:
            return []

    monkeypatch.setattr(real, "_client", lambda: Ok())
    assert await real.reachable() is True

    def refuse() -> Any:
        raise ConnectionError("down")

    monkeypatch.setattr(real, "_client", refuse)
    assert await real.reachable() is False
