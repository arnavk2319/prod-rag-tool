"""T-075: failed ingest leaves no active empty document; model-chain health entry; compose names."""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from rag_platform.adapters.fakes import FakeDocumentRepository, FakeObjectStore
from rag_platform.domain.documents import DocRow, DocStatus, Document, Outcome
from rag_platform.services import system_health
from rag_platform.services.ingest.jobs import IngestJob, job_id_for
from rag_platform.services.ingest.pipeline import IngestPipeline, VersionRejected
from rag_platform.services.ingest.submit import submit_upload
from rag_platform.services.system_health import ServiceStatus

ROOT = Path(__file__).resolve().parents[2]
TENANT = "t1"
_REAL = httpx.AsyncClient
TEXT = ("A paragraph about river stones and market gardens in the harbor town. " * 20).encode()


class _Docs(FakeDocumentRepository):
    async def register(  # type: ignore[override]
        self, tenant_id: str, doc_hash: str, doc_id: str, title: str, **_: Any
    ) -> tuple[Document, Outcome]:
        return await super().register(tenant_id, doc_hash, doc_id, title)

    async def list_active(self, tenant_id: str, doc_ids: Sequence[str]) -> list[DocRow]:
        out = []
        for i in doc_ids:
            d = self._rows.get((tenant_id, i))
            if d is not None and d.status == "active":
                out.append(DocRow(d, frozenset({"staff"}), dt.date(2024, 1, 1), None))
        return out


class _Jobs:
    def __init__(self) -> None:
        self.state: dict[str, str] = {}

    async def create(self, job: IngestJob) -> bool:
        return self.state.setdefault(job.job_id, "queued") == "queued" and True

    async def status(self, tenant_id: str, job_id: str) -> str | None:
        return self.state.get(job_id)

    async def set_status(self, tenant_id: str, job_id: str, status: str, **_: Any) -> None:
        self.state[job_id] = status

    async def doc_id(self, *_: Any) -> None:
        return None

    async def requeue(self, tenant_id: str, job_id: str) -> None:
        self.state[job_id] = "queued"


class _Queue:
    async def publish(self, job: IngestJob) -> None:
        return None


def _setup(fail: BaseException | None) -> tuple[IngestPipeline, _Docs, _Jobs, FakeObjectStore, str]:
    docs, jobs, store = _Docs(), _Jobs(), FakeObjectStore()
    pipe = IngestPipeline(
        store=cast(Any, store), docs=cast(Any, docs), jobs=cast(Any, jobs),
        writer=cast(Any, SimpleNamespace(live_version=None)), gate=cast(Any, None),
        policies=cast(Any, None),
        embedder=cast(Any, None),
    )  # fmt: skip
    state = {"fail": fail}

    async def stage(*_: Any, **__: Any) -> None:
        if state["fail"] is not None:
            raise state["fail"]

    pipe._stage = stage  # type: ignore[method-assign]
    pipe._state = state  # type: ignore[attr-defined]
    return pipe, docs, jobs, store, hashlib.sha256(TEXT).hexdigest()


async def _run(pipe: IngestPipeline, store: FakeObjectStore, sha: str) -> str:
    await store.put(TENANT, TEXT, "text/plain")
    job = IngestJob(
        job_id=job_id_for(TENANT, sha), tenant_id=TENANT, raw_sha256=sha, filename="a.txt",
        acl_labels=("staff",),
    )  # fmt: skip
    return await pipe.process(job)


async def test_failed_stage_retires_the_new_document() -> None:
    pipe, docs, _jobs, store, sha = _setup(RuntimeError("boom"))
    assert await _run(pipe, store, sha) == "failed"
    doc = await docs.get_by_hash(TENANT, sha)
    assert doc is not None and doc.status == "retired"
    assert await docs.list_active(TENANT, [doc.doc_id]) == []


async def test_rejected_version_retires_and_reupload_works() -> None:
    pipe, docs, jobs, store, sha = _setup(VersionRejected())
    assert await _run(pipe, store, sha) == "rejected"
    doc = await docs.get_by_hash(TENANT, sha)
    assert doc is not None and doc.status == "retired"
    # re-upload of the same bytes by a non-admin (may_revive False): allowed, job re-queued
    sub = await submit_upload(
        store=cast(Any, store), jobs=cast(Any, jobs), queue=cast(Any, _Queue()),
        docs=cast(Any, docs), tenant_id=TENANT, filename="a.txt", data=TEXT,
        acl_labels=("staff",), may_revive=False,
    )  # fmt: skip
    assert not sub.duplicate
    pipe._state["fail"] = None  # type: ignore[attr-defined]
    jobs.state[sub.job_id] = "queued"
    assert await pipe.process(IngestJob(
        job_id=sub.job_id, tenant_id=TENANT, raw_sha256=sha, filename="a.txt",
        acl_labels=("staff",), attempt=1,
    )) == "done"  # fmt: skip
    again = await docs.get_by_hash(TENANT, sha)
    assert again is not None and again.status == "active"


async def test_deleted_document_still_needs_admin_to_return() -> None:
    from rag_platform.domain.errors import Conflict

    pipe, docs, jobs, store, sha = _setup(None)
    assert await _run(pipe, store, sha) == "done"
    await docs.set_status(TENANT, (await docs.get_by_hash(TENANT, sha)).doc_id, "retired")  # type: ignore[union-attr]
    with pytest.raises(Conflict):
        await submit_upload(
            store=cast(Any, store), jobs=cast(Any, jobs), queue=cast(Any, _Queue()),
            docs=cast(Any, docs), tenant_id=TENANT, filename="a.txt", data=TEXT,
            acl_labels=("staff",), may_revive=False,
        )  # fmt: skip


async def test_failure_on_duplicate_keeps_the_existing_active_document() -> None:
    pipe, docs, _jobs, store, sha = _setup(None)
    await docs.register(TENANT, sha, "doc-" + sha[:12], "a.txt")  # indexed by an earlier upload
    pipe._state["fail"] = RuntimeError("boom")  # type: ignore[attr-defined]
    assert await _run(pipe, store, sha) == "failed"
    doc = await docs.get_by_hash(TENANT, sha)
    assert doc is not None and doc.status == "active"


async def test_retire_failure_is_swallowed() -> None:
    pipe, docs, _jobs, store, sha = _setup(RuntimeError("boom"))

    async def bad(tenant_id: str, doc_id: str, status: DocStatus) -> Document:
        raise OSError("db down")

    docs.set_status = bad  # type: ignore[method-assign]
    assert await _run(pipe, store, sha) == "failed"


# ---- model chain health --------------------------------------------------------------------


def _patch(
    monkeypatch: pytest.MonkeyPatch, primary: tuple[str, str, float] | str, handler: Any
) -> None:
    monkeypatch.setattr(system_health, "_chain_cache", None)  # monkeypatch resets it afterwards
    monkeypatch.setattr(system_health, "_primary_model", lambda: primary)
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: _REAL(transport=httpx.MockTransport(handler), **kw),
    )  # fmt: skip


async def test_chain_ok_when_primary_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, ("http://o:1", "gemma3:4b", 1.0), lambda r: httpx.Response(
        200, json={"models": [{"name": "gemma3:4b", "model": "gemma3:4b"}]}))  # fmt: skip
    st, detail = await system_health.model_chain_probe()
    assert st is ServiceStatus.ok and detail == "primary model reachable"


async def test_chain_down_when_model_missing_or_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch(monkeypatch, ("http://o:1", "nope:1b", 1.0), lambda r: httpx.Response(
        200, json={"models": [{"name": "gemma3:4b"}]}))  # fmt: skip
    st, detail = await system_health.model_chain_probe()
    assert st is ServiceStatus.down and "not available" in (detail or "")

    def refuse(r: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("secret-host refused")

    _patch(monkeypatch, ("http://o:1", "gemma3:4b", 1.0), refuse)
    st, detail = await system_health.model_chain_probe()
    assert st is ServiceStatus.down and "secret" not in (detail or "")
    _patch(monkeypatch, ("http://o:1", "m", 1.0), lambda r: httpx.Response(500))
    assert (await system_health.model_chain_probe())[0] is ServiceStatus.down
    _patch(monkeypatch, ("http://o:1", "m", 1.0), lambda r: httpx.Response(200, text="not json"))
    assert (await system_health.model_chain_probe())[0] is ServiceStatus.down


async def test_chain_no_ollama_model_is_ok_and_result_is_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def h(r: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"models": [{"name": "m:latest"}]})

    _patch(monkeypatch, "no chat model configured, extractive answers only", h)
    assert (await system_health.model_chain_probe())[0] is ServiceStatus.ok and not calls
    monkeypatch.setattr(system_health, "_chain_cache", None)
    monkeypatch.setattr(system_health, "_primary_model", lambda: ("http://o:1", "m", 1.0))
    await system_health.model_chain_probe()
    await system_health.model_chain_probe()
    assert len(calls) == 1  # second call served from the 15 s cache


def test_models_file_variable_name_in_docs_and_compose() -> None:
    compose = (ROOT / "compose.yaml").read_text()
    assert "MODELS_FILE: /app" not in compose and "LLM_MODELS_CONFIG: /app" in compose
    assert "MODELS_FILE" in (ROOT / "scripts/ollama-pull.sh").read_text()  # alias kept


# ---- re-upload after a failed ingest versus an admin delete ---------------------------------


async def _reupload(pipe: IngestPipeline, docs: _Docs, jobs: _Jobs, store: FakeObjectStore) -> Any:
    return await submit_upload(
        store=cast(Any, store), jobs=cast(Any, jobs), queue=cast(Any, _Queue()),
        docs=cast(Any, docs), tenant_id=TENANT, filename="a.txt", data=TEXT,
        acl_labels=("staff",), may_revive=False,
    )  # fmt: skip


async def _admin_delete(docs: _Docs, store: FakeObjectStore, sha: str) -> None:
    """What DELETE /documents/{id} does: retire the row and drop the raw object."""
    doc = await docs.get_by_hash(TENANT, sha)
    assert doc is not None
    await docs.set_status(TENANT, doc.doc_id, "retired")
    await store.delete(TENANT, sha)


async def test_admin_delete_of_active_doc_with_legacy_failed_job_is_not_revivable() -> None:
    from rag_platform.domain.errors import Conflict

    pipe, docs, jobs, store, sha = _setup(None)
    await docs.register(TENANT, sha, "doc-" + sha[:12], "a.txt")  # active, from before the fix
    await store.put(TENANT, TEXT, "text/plain")
    jobs.state[job_id_for(TENANT, sha)] = "failed"
    await _admin_delete(docs, store, sha)
    with pytest.raises(Conflict):
        await _reupload(pipe, docs, jobs, store)


async def test_admin_delete_in_flight_then_job_fails_is_not_revivable() -> None:
    from rag_platform.domain.errors import Conflict

    pipe, docs, jobs, store, sha = _setup(None)
    await store.put(TENANT, TEXT, "text/plain")
    job = IngestJob(
        job_id=job_id_for(TENANT, sha), tenant_id=TENANT, raw_sha256=sha, filename="a.txt",
        acl_labels=("staff",),
    )  # fmt: skip
    await docs.register(TENANT, sha, "doc-" + sha[:12], "a.txt")
    await _admin_delete(docs, store, sha)  # delete lands while the job is running
    jobs.state[job.job_id] = "failed"  # ...and the job then fails
    with pytest.raises(Conflict):
        await _reupload(pipe, docs, jobs, store)


async def test_quarantined_job_needs_admin() -> None:
    from rag_platform.domain.errors import Conflict

    pipe, docs, jobs, store, sha = _setup(None)
    await store.put(TENANT, TEXT, "text/plain")
    await docs.register(TENANT, sha, "doc-" + sha[:12], "a.txt")
    await docs.set_status(TENANT, "doc-" + sha[:12], "retired")
    jobs.state[job_id_for(TENANT, sha)] = "quarantined"
    with pytest.raises(Conflict):
        await _reupload(pipe, docs, jobs, store)
