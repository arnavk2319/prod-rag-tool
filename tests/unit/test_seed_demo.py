"""`make seed` and the worker wiring: idempotency, tenant-scoped labels, no secrets, live base."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rag_platform.cli import seed_demo
from rag_platform.services.ingest.jobs import JobStatus, index_version_for
from rag_platform.settings import Settings
from rag_platform.worker import wiring

ROOT = Path(__file__).resolve().parents[2]


def test_only_active_synthetic_documents_are_seeded_for_both_tenants() -> None:
    docs = seed_demo._active_docs()
    manifest = json.loads((ROOT / "data/corpus/manifest.yaml").read_text())
    assert docs and all(d["status"] == "active" for d in docs)
    assert {d["tenant"] for d in docs} == {"bank-a", "bank-b"}
    assert len(docs) == sum(d["status"] == "active" for d in manifest["documents"])
    assert all((ROOT / "data/corpus" / str(d["source_file"])).is_file() for d in docs)
    assert all(str(d["source_file"]).startswith(str(d["tenant"]) + "/") for d in docs)


class _Harness:
    """Replaces the database-facing pieces so `_ingest` runs without Postgres."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, existing: bool) -> None:
        self.existing = existing
        self.submitted: list[dict[str, Any]] = []
        self.committed: list[str] = []
        self.ran = 0
        h = self

        class FakeIngest:
            def __init__(self, s: Settings, *, admin_dsn: str | None = None) -> None:
                self.dsn = "postgresql://svc@db/x"
                self.store = self.docs = self.policies = self.gate = object()
                self.jobs = SimpleNamespace(status=self._status)
                self.pipeline = object()

            async def _status(self, tenant: str, job: str) -> str:
                return JobStatus.DONE

        class FakeWorker:
            def __init__(self, *a: Any, **k: Any) -> None:
                pass

            async def run_once(self) -> bool:
                h.ran += 1
                return True

        class FakeSvc:
            def __init__(self, *a: Any, **k: Any) -> None:
                pass

            async def commit(self, version: str) -> None:
                h.committed.append(version)

        async def fake_submit(**kw: Any) -> Any:
            h.submitted.append(kw)
            n = len(h.submitted)
            return SimpleNamespace(job_id=f"job{n}", duplicate=h.existing)

        monkeypatch.setattr(seed_demo, "Ingest", FakeIngest)
        monkeypatch.setattr(seed_demo, "IngestWorker", FakeWorker)
        monkeypatch.setattr(seed_demo, "IndexVersionService", FakeSvc)
        monkeypatch.setattr(seed_demo, "SqlIndexVersionStore", lambda *a, **k: object())
        monkeypatch.setattr(seed_demo, "submit_upload", fake_submit)


async def test_second_run_changes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    h = _Harness(monkeypatch, existing=True)
    new, total, version = await seed_demo._ingest()
    assert (new, version) == (0, None) and total == len(seed_demo._active_docs())
    assert h.committed == [] and h.ran == 0  # nothing staged, nothing committed


async def test_first_run_commits_one_version_per_document_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, existing=False)
    new, total, version = await seed_demo._ingest()
    assert new == total and h.ran == total
    assert h.committed == [index_version_for(f"job{i}") for i in range(1, total + 1)]
    assert version == h.committed[-1]


async def test_every_upload_is_tenant_scoped_with_its_manifest_labels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h = _Harness(monkeypatch, existing=True)
    await seed_demo._ingest()
    docs = seed_demo._active_docs()
    assert len(h.submitted) == len(docs)
    for kw, d in zip(h.submitted, docs, strict=True):
        assert kw["tenant_id"] == d["tenant"]
        assert kw["acl_labels"] == tuple(d["labels"])  # type: ignore[arg-type]
        assert kw["filename"] == Path(str(d["source_file"])).name


async def test_a_failed_ingest_stops_the_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    _Harness(monkeypatch, existing=False)

    async def failed(self: Any, tenant: str, job: str) -> str:
        return JobStatus.FAILED

    monkeypatch.setattr(seed_demo.Ingest, "_status", failed)
    with pytest.raises(RuntimeError, match="ended as failed"):
        await seed_demo._ingest()


def test_main_requires_env_and_never_prints_credentials(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("SEED_DATABASE_URL", raising=False)
    assert seed_demo.main() == 2
    secret = "s3cr3t-owner-pw"  # noqa: S105 - test marker, not a credential
    monkeypatch.setenv("SEED_DATABASE_URL", f"postgresql://rag_owner:{secret}@db/x")
    monkeypatch.setenv("DATABASE_URL", f"postgresql://rag_svc:{secret}@db/x")
    monkeypatch.setattr(seed_demo, "seed_role_labels", lambda dsn: 10)

    async def fake_ingest() -> tuple[int, int, str | None]:
        return 0, 18, None

    monkeypatch.setattr(seed_demo, "_ingest", fake_ingest)
    assert seed_demo.main() == 0
    out = capsys.readouterr()
    assert secret not in out.out + out.err
    assert "unchanged" in out.out


async def test_worker_base_version_is_the_live_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class Conn:
        async def execute(self, q: str) -> Any:
            seen.append(q)
            return SimpleNamespace(fetchone=self._one)

        async def _one(self) -> dict[str, str] | None:
            return {"index_version": "iv-live"}

    class Tx:
        async def __aenter__(self) -> Conn:
            return Conn()

        async def __aexit__(self, *a: Any) -> None:
            return None

    monkeypatch.setattr(wiring, "tx", lambda dsn: Tx())
    ing = wiring.Ingest(Settings(), admin_dsn=None)
    assert await ing.base_version() == "iv-live"
    assert "index_alias" in seen[0] and "'live'" in seen[0]
    assert "staged" not in seen[0]  # a staged version must extend live so commit sees its parent


def test_worker_uses_rpc_partitions_unless_an_operator_dsn_is_given() -> None:
    worker = wiring.Ingest(Settings())
    assert isinstance(worker.pipeline._writer, wiring.RpcIndexWriter)
    operator = wiring.Ingest(Settings(), admin_dsn="postgresql://owner@db/x")
    assert not isinstance(operator.pipeline._writer, wiring.RpcIndexWriter)
