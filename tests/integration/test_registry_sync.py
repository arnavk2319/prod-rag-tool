"""T-028: registry_sync gate, audit, canary, rag_app grants, and serving independence from MLflow.

Skipped unless TEST_DATABASE_URL points at a throwaway Postgres with pgvector >= 0.8.
"""

import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from rag_platform.adapters import _pg, sql_registry
from rag_platform.adapters.registry_sync import sync_pointer
from rag_platform.domain.errors import Conflict
from rag_platform.generation_settings import GenerationSettings
from rag_platform.llm import ChainConfig, LLMClient, MockProvider
from rag_platform.services.generation.service import GenerationService
from rag_platform.services.generation.trace import InMemoryTraceWriter
from rag_platform.services.registry import PointerCache
from rag_platform.services.retrieval.service import RetrievalResult

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
TENANT = "t-reg"
NAME = "rag-answer"
WIPE = ("DROP " + "SCHEMA public CASCADE", "CREATE SCHEMA public")


def _reset(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        for stmt in WIPE:
            c.execute(stmt)  # type: ignore[arg-type]
        c.execute("DROP EXTENSION IF EXISTS vector CASCADE")  # type: ignore[arg-type]


@pytest.fixture
def dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    d = url.replace("postgresql+psycopg://", "postgresql://")
    try:
        _reset(d)
    except psycopg.OperationalError:
        pytest.skip("TEST_DATABASE_URL unreachable")
    monkeypatch.setenv("DATABASE_URL", d.replace("postgresql://", "postgresql+psycopg://"))
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    yield d
    _reset(d)


def q(dsn: str, sql: str, *args: Any) -> list[tuple[Any, ...]]:
    with psycopg.connect(dsn, autocommit=True) as c:
        cur = c.execute(sql, args)  # type: ignore[call-overload]
        return cur.fetchall() if cur.description else []


def gate(dsn: str, version: str, *, passed: bool = True, metrics: str | None = None,
         name: str = NAME) -> None:  # fmt: skip
    """Insert a gate_runs row; `metrics` is raw JSON text so NaN-like payloads can be tried."""
    k = sql_registry.gate_kind(name, version)
    q(
        dsn,
        "INSERT INTO gate_runs (gate_run_id, kind, passed, metrics) VALUES (%s, %s, %s, %s::jsonb)",
        f"g-{k}-{passed}-{metrics}",
        k,
        passed,
        metrics or '{"faithfulness": 0.9}',
    )


async def sync(dsn: str, version: str, *, role: str | None = None) -> str | None:
    async with _pg.tx(dsn, role=role, tenant_id=TENANT) as conn:
        return await sync_pointer(conn, name=NAME, version=version, tenant_id=TENANT, actor="u1")


def counts(dsn: str) -> tuple[int, int]:
    p = q(dsn, "SELECT count(*) FROM registry_pointers")[0][0]
    a = q(dsn, "SELECT count(*) FROM audit_log WHERE action = 'admin.registry.pointer_set'")[0][0]
    return p, a


async def test_refuses_without_gate_run_and_writes_nothing(dsn: str) -> None:
    with pytest.raises(Conflict):
        await sync(dsn, "1")
    assert counts(dsn) == (0, 0)


async def test_refuses_gate_for_other_version_or_name(dsn: str) -> None:
    gate(dsn, "2")
    gate(dsn, "1", name="rag-rewrite")
    with pytest.raises(Conflict):
        await sync(dsn, "1")
    assert counts(dsn) == (0, 0)


async def test_refuses_failed_gate_row(dsn: str) -> None:
    gate(dsn, "1", passed=False)
    with pytest.raises(Conflict):
        await sync(dsn, "1")
    assert counts(dsn) == (0, 0)


@pytest.mark.parametrize("metrics", ["{}", '{"f": "NaN"}', '{"f": "x"}', '{"f": true}'])
async def test_refuses_empty_or_unclean_metrics(dsn: str, metrics: str) -> None:
    gate(dsn, "1", metrics=metrics)
    with pytest.raises(Conflict):
        await sync(dsn, "1")
    assert counts(dsn) == (0, 0)


async def test_passing_gate_upserts_pointer_and_audit_in_same_tx(dsn: str) -> None:
    gate(dsn, "1")
    gate(dsn, "2")
    assert await sync(dsn, "1") is None
    assert await sync(dsn, "2") == "1"
    assert q(dsn, "SELECT name, prompt_version, canary_percent FROM registry_pointers") == [
        (NAME, "2", 0)
    ]
    rows = q(
        dsn,
        "SELECT actor, target, detail FROM audit_log WHERE action = 'admin.registry.pointer_set' "
        "ORDER BY audit_id",
    )
    assert [(r[0], r[1]) for r in rows] == [("u1", NAME)] * 2
    assert rows[0][2] == {"name": NAME, "old": None, "new": "1"}
    assert rows[1][2] == {"name": NAME, "old": "1", "new": "2"}


async def test_refused_second_sync_leaves_first_state_untouched(dsn: str) -> None:
    gate(dsn, "1")
    await sync(dsn, "1")
    with pytest.raises(Conflict):
        await sync(dsn, "7")
    assert q(dsn, "SELECT prompt_version FROM registry_pointers") == [("1",)]
    assert counts(dsn) == (1, 1)


async def test_exception_after_write_rolls_back_pointer_and_audit(dsn: str) -> None:
    gate(dsn, "1")
    with pytest.raises(RuntimeError):
        async with _pg.tx(dsn, role=None, tenant_id=TENANT) as conn:
            await sync_pointer(conn, name=NAME, version="1", tenant_id=TENANT, actor="u1")
            raise RuntimeError("abort")
    assert counts(dsn) == (0, 0)


async def test_canary_percent_stays_zero_even_if_preset(dsn: str) -> None:
    q(dsn, "INSERT INTO registry_pointers (name, prompt_version, canary_percent) "
           "VALUES (%s, '0', 40)", NAME)  # fmt: skip
    gate(dsn, "1")
    assert await sync(dsn, "1") == "0"
    assert q(dsn, "SELECT canary_percent FROM registry_pointers") == [(0,)]


async def test_real_rag_app_role_can_sync(dsn: str) -> None:
    gate(dsn, "1")
    assert await sync(dsn, "1", role="rag_app") is None
    assert counts(dsn) == (1, 1)


# ---- serving ----------------------------------------------------------------------------------


async def test_cache_serves_pointer_and_keeps_last_known_good_on_db_error(dsn: str) -> None:
    gate(dsn, "1")
    await sync(dsn, "1")
    now = [0.0]
    fail = [False]

    async def fetch() -> dict[str, str]:
        if fail[0]:
            raise psycopg.OperationalError("db gone")
        async with _pg.tx(dsn) as conn:
            return await sql_registry.list_pointers(conn)

    cache = PointerCache(fetch, clock=lambda: now[0])
    assert await cache.get(NAME) == "1"
    fail[0] = True
    now[0] += 60
    assert await cache.get(NAME) == "1"
    assert await cache.get("unknown") is None


class WeakRetriever:
    async def retrieve(self, query, *, tenant_id, user_labels, as_of=None):  # type: ignore[no-untyped-def]
        return RetrievalResult("weak", (), {}, "iv1", None, ())


def _service(pointers: PointerCache | None) -> tuple[GenerationService, InMemoryTraceWriter]:
    chain = ChainConfig.model_validate(
        {"models": [{"name": "fake-extractive", "kind": "fake-extractive"}]}
    )
    w = InMemoryTraceWriter()
    svc = GenerationService(
        WeakRetriever(), LLMClient(chain, MockProvider()),
        settings=GenerationSettings(), traces=w, pointers=pointers,
    )  # fmt: skip
    return svc, w


async def test_answer_records_registry_prompt_and_is_identical_when_fetch_raises(dsn: str) -> None:
    gate(dsn, "5")
    await sync(dsn, "5")

    async def good() -> dict[str, str]:
        async with _pg.tx(dsn) as conn:
            return await sql_registry.list_pointers(conn)

    async def broken() -> dict[str, str]:
        raise psycopg.OperationalError("db gone")

    svc1, w1 = _service(PointerCache(good))
    svc2, w2 = _service(PointerCache(broken))
    svc3, w3 = _service(None)
    r1 = await svc1.answer("q?", tenant_id=TENANT, user_labels=frozenset())
    r2 = await svc2.answer("q?", tenant_id=TENANT, user_labels=frozenset())
    r3 = await svc3.answer("q?", tenant_id=TENANT, user_labels=frozenset())
    assert w1.records[0].versions["registry_prompt"] == "5"
    assert w2.records[0].versions["registry_prompt"] is None
    assert w3.records[0].versions["registry_prompt"] is None
    assert (r1.outcome, r1.answer, r1.mode) == (r2.outcome, r2.answer, r2.mode)
    assert (r2.outcome, r2.answer, r2.mode) == (r3.outcome, r3.answer, r3.mode)


def test_serving_modules_do_not_import_mlflow() -> None:
    code = (
        "import sys, rag_platform.services.registry, rag_platform.adapters.sql_registry, "
        "rag_platform.api.chat_deps; print('mlflow' in sys.modules)"
    )
    out = subprocess.run(  # noqa: S603
        [sys.executable, "-I", "-c", code],
        capture_output=True, text=True, check=True, cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
    )  # fmt: skip
    assert out.stdout.strip() == "False", out.stderr
