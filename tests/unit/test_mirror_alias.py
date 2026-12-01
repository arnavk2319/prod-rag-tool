"""R4-4: `candidate` follows the newest registered version after a late catch-up (fakes only)."""

from typing import Any

from rag_platform.adapters.fakes import FakeAuditLog, FakeClock
from rag_platform.adapters.policy_fakes import FakePolicyRepository, FakeRegistryMirror
from rag_platform.domain.policy import RejectReason
from rag_platform.services.policy_gate import PolicyGate, sync_cycle
from tests.unit.test_policy_gate import OK, draft


class LateFirst(FakeRegistryMirror):
    """Registry refuses (deterministic no) the first policy while it is catching up."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse: set[str] = set()

    async def register_candidate(self, policy: Any) -> str | None:
        if policy.policy_id in self.refuse:
            return None
        return await super().register_candidate(policy)


async def test_mirror_alias_candidate_follows_newest_after_late_registration() -> None:
    repo = FakePolicyRepository()
    mirror = LateFirst()
    clock = FakeClock()
    gate = PolicyGate(repo, FakeAuditLog(), clock, mirror, None)
    a = await gate.declare(draft(index_version="v21", ingest_run_id="r21"), declared_by="t")
    await gate.verify(a.policy_id, OK)
    await gate.mark_indexed(a.policy_id)
    await gate.mark_committed(a.policy_id)
    clock.advance(60)
    b = await gate.declare(draft(index_version="v22", ingest_run_id="r22"), declared_by="t")
    mirror.refuse = {a.policy_id}  # 22 registers first; 21 arrives late
    first = await sync_cycle(repo, mirror)
    assert first.synced == 1 and not first.failed
    mirror.refuse = set()
    second = await sync_cycle(repo, mirror)
    assert second.synced == 1
    v21 = (await repo.get(a.policy_id)).mlflow_model_version  # type: ignore[union-attr]
    v22 = (await repo.get(b.policy_id)).mlflow_model_version  # type: ignore[union-attr]
    assert v21 != v22
    assert mirror.aliases == {"candidate": v22, "champion": v21}
    before = dict(mirror.aliases)
    await sync_cycle(repo, mirror)  # idempotent: nothing pending, aliases unchanged
    assert mirror.aliases == before


class FlakyRepoint(FakeRegistryMirror):
    def __init__(self) -> None:
        super().__init__()
        self.fail_once = True
        self.repoints = 0

    async def repoint_candidate(self, policy: Any) -> bool:
        if self.fail_once:
            self.fail_once = False
            raise ConnectionError("down")
        self.repoints += 1
        return await super().repoint_candidate(policy)


async def test_mirror_alias_failed_repoint_retried_with_nothing_to_sync() -> None:
    repo = FakePolicyRepository()
    mirror = FlakyRepoint()
    gate = PolicyGate(repo, FakeAuditLog(), FakeClock(), mirror, None)
    p = await gate.declare(draft(index_version="v1", ingest_run_id="r1"), declared_by="t")
    memo: dict[str, str] = {}
    first = await sync_cycle(repo, mirror, repointed=memo)
    assert first.failed and "candidate" not in memo
    second = await sync_cycle(repo, mirror, repointed=memo)  # nothing unsynced now
    assert second.synced == 0 and not second.failed
    assert mirror.aliases["candidate"] == (await repo.get(p.policy_id)).mlflow_model_version  # type: ignore[union-attr]
    await sync_cycle(repo, mirror, repointed=memo)
    assert mirror.repoints == 1  # unchanged target: no further call


async def test_mirror_alias_rejected_policy_is_not_a_candidate() -> None:
    repo = FakePolicyRepository()
    mirror = FakeRegistryMirror()
    clock = FakeClock()
    gate = PolicyGate(repo, FakeAuditLog(), clock, mirror, None)
    a = await gate.declare(draft(index_version="v1", ingest_run_id="r1"), declared_by="t")
    clock.advance(60)
    b = await gate.declare(draft(index_version="v2", ingest_run_id="r2"), declared_by="t")
    await sync_cycle(repo, mirror)
    await gate.reject(b.policy_id, RejectReason(next(iter(RejectReason))))
    await sync_cycle(repo, mirror)
    assert mirror.aliases["candidate"] == (await repo.get(a.policy_id)).mlflow_model_version  # type: ignore[union-attr]
