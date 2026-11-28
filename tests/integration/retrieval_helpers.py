"""Shared seed and wiring for the T-012 retrieval tests (real Postgres, hash embedder)."""

import os
import random
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config

from rag_platform.adapters.embedders import HashEmbedder
from rag_platform.adapters.fakes import FakeClock
from rag_platform.adapters.sql_index_writer import vector_literal
from rag_platform.adapters.sql_retrieval import SqlHybridSearch
from rag_platform.domain.ports import ScoredChunk
from rag_platform.services.retrieval.service import RetrievalConfig, RetrievalService

ROOT = Path(__file__).resolve().parents[2]
WIPE = ("DROP " + "SCHEMA public CASCADE", "CREATE SCHEMA public")
DROP_EXT = "DROP " + "EXTENSION IF EXISTS vector CASCADE"
TODAY = date(2026, 6, 1)
EMB = HashEmbedder()


def migrated_dsn(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Yield a freshly migrated database (skips without TEST_DATABASE_URL); wipes it afterwards."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL not set")
    d = url.replace("postgresql+psycopg://", "postgresql://")

    def reset() -> None:
        with psycopg.connect(d, autocommit=True) as c:
            for stmt in WIPE:
                c.execute(stmt)  # type: ignore[arg-type]
            c.execute(DROP_EXT)  # type: ignore[arg-type]

    try:
        reset()
    except psycopg.OperationalError:
        pytest.skip("TEST_DATABASE_URL unreachable")
    monkeypatch.setenv("DATABASE_URL", d.replace("postgresql://", "postgresql+psycopg://"))
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    yield d
    reset()


class OverlapReranker:
    """Deterministic reranker: score = number of query words in the child. Counts its calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def rerank(self, query: str, candidates: Sequence[ScoredChunk]) -> list[ScoredChunk]:
        self.calls += 1
        words = set(query.lower().split())
        out = [
            replace(c, score=float(len(words & set(c.chunk.text.lower().replace(".", "").split()))))
            for c in candidates
        ]
        return sorted(out, key=lambda c: (-c.score, c.chunk.chunk_id))


class CountingProvider:
    """Stands in for any model provider: the weak path must never touch it."""

    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, prompt: str, *, max_tokens: int) -> object:
        self.calls += 1
        raise AssertionError("model called")


@dataclass
class Doc:
    parent_id: str
    text: str  # parent text; also the child text unless `children` is given
    tenant: str = "t1"
    labels: tuple[str, ...] = ("staff",)
    child_labels: tuple[str, ...] | None = None  # None = same as the parent
    effective: date = date(2024, 1, 1)
    expires: date | None = None
    child_effective: date | None = None
    child_expires: date | None = None
    doc_id: str | None = None
    version: str = "v1"
    children: list[tuple[str, str]] = field(default_factory=list)  # (chunk_id, text)


def make_version(c: psycopg.Connection, version: str) -> None:
    c.execute(
        "INSERT INTO index_versions (index_version, embedding_model, chunker_version, status) "
        "VALUES (%s, %s, 'c1', 'committed') ON CONFLICT DO NOTHING",
        (version, EMB.model_id),
    )
    c.execute("SELECT create_chunks_partition(%s)", (version,))


def set_live(c: psycopg.Connection, version: str) -> None:
    c.execute(
        "INSERT INTO index_alias (alias, index_version) VALUES ('live', %s) "
        "ON CONFLICT (alias) DO UPDATE SET index_version = EXCLUDED.index_version",
        (version,),
    )


def seed(dsn: str, docs: Sequence[Doc], *, live: str | None = "v1") -> None:
    """Superuser inserts (bypass RLS). Children default to one child holding the parent text."""
    with psycopg.connect(dsn) as c:
        for v in sorted({d.version for d in docs}):
            make_version(c, v)
        for d in docs:
            kids = d.children or [(f"c-{d.parent_id}", d.text)]
            vecs = [EMB._one(t) for _, t in kids]  # noqa: SLF001
            doc_id = d.doc_id or f"doc-{d.parent_id}"
            c.execute(
                "INSERT INTO parent_chunks (index_version, tenant_id, parent_id, doc_id, ordinal, "
                "text, token_count, acl_labels, doc_hash, span_start, span_end, effective_date, "
                "expires_date, chunker_version, heading_path) "
                "VALUES (%s,%s,%s,%s,0,%s,%s,%s,'h',0,%s,%s,%s,'c1','Policy > Section')",
                (d.version, d.tenant, d.parent_id, doc_id, d.text, len(d.text.split()),
                 list(d.labels), len(d.text), d.effective, d.expires),
            )  # fmt: skip
            cl = d.labels if d.child_labels is None else d.child_labels
            c_eff = d.child_effective or d.effective
            c_exp = d.child_expires if (d.child_effective or d.child_expires) else d.expires
            for i, ((cid, text), v) in enumerate(zip(kids, vecs, strict=True)):
                c.execute(
                    "INSERT INTO chunks (chunk_id, index_version, tenant_id, doc_id, ordinal, "
                    "text, span_start, span_end, acl_labels, effective_date, expires_date, "
                    "embedding_model, chunker_version, embedding, parent_id) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'c1',%s::vector,%s)",
                    (cid, d.version, d.tenant, doc_id, i, text, i * 10, i * 10 + len(text),
                     list(cl), c_eff, c_exp, EMB.model_id, vector_literal(v), d.parent_id),
                )  # fmt: skip
        if live:
            set_live(c, live)
        c.commit()


def bulk_seed(dsn: str, *, tenants: Sequence[tuple[str, int]], seed_no: int = 7) -> None:
    """Random-vector children; `tenants` = (tenant, row count). One parent per child."""
    rng = random.Random(seed_no)  # noqa: S311
    with psycopg.connect(dsn) as c:
        make_version(c, "v1")
        set_live(c, "v1")
        with c.cursor() as cur:
            i = 0
            for tenant, count in tenants:
                for _ in range(count):
                    i += 1
                    vec = [rng.gauss(0, 1) for _ in range(384)]
                    cur.execute(
                        "INSERT INTO parent_chunks (index_version, tenant_id, parent_id, doc_id, "
                        "ordinal, text, token_count, acl_labels, doc_hash, span_start, span_end, "
                        "effective_date, chunker_version) VALUES ('v1', %s, %s, %s, 0, %s, 5, "
                        "'{staff}', 'h', 0, 10, '2024-01-01', 'c1')",
                        (tenant, f"p{i}", f"d{i}", f"alpha{i} beta gamma"),
                    )
                    cur.execute(
                        "INSERT INTO chunks (chunk_id, index_version, tenant_id, doc_id, ordinal, "
                        "text, span_start, span_end, acl_labels, effective_date, embedding_model, "
                        "chunker_version, embedding, parent_id) VALUES (%s, 'v1', %s, %s, 0, %s, "
                        "0, 10, '{staff}', '2024-01-01', 'm', 'c1', %s::vector, %s)",
                        (f"c{i}", tenant, f"d{i}", f"alpha{i} beta gamma", vector_literal(vec),
                         f"p{i}"),
                    )  # fmt: skip
        c.execute("ANALYZE chunks")
        c.execute("ANALYZE parent_chunks")
        c.commit()


def service(
    dsn: str, reranker: OverlapReranker | None = None, **cfg: object
) -> tuple[RetrievalService, OverlapReranker]:
    rr = reranker or OverlapReranker()
    conf = RetrievalConfig(**cfg)  # type: ignore[arg-type]
    clock = FakeClock(datetime(2026, 6, 1, tzinfo=UTC))
    return RetrievalService(SqlHybridSearch(dsn, conf), EMB, rr, clock, conf), rr


def force_hnsw_path(dsn: str) -> None:
    """Throwaway DB only: remove the b-tree and gin indexes on chunks so the planner cannot
    answer a selective tenant filter exactly and must use the HNSW index, as on a large table."""
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("ALTER TABLE chunks DROP CONSTRAINT chunks_pkey")
        for idx in ("chunks_tenant_idx", "chunks_acl_idx", "chunks_parent_idx"):
            c.execute(f"DROP INDEX {idx}")  # type: ignore[arg-type]  # noqa: S608
