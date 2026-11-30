"""Throwaway-database setup for the perf run: migrate, seed the golden corpus plus filler rows.

The target database is wiped (schema dropped), so it must be a local throwaway Postgres with
pgvector: `PERF_DATABASE_URL` (falls back to `TEST_DATABASE_URL`). Non-local hosts are refused,
and so are database names without 'perf' or 'test' unless `PERF_CONFIRM_WIPE=1`.
Tenants map to the API tenants: acme -> bank-a, globex -> bank-b; labels staff/finance/hr ->
public/internal/restricted-credit so the seeded viewer sees what the corpus's employee sees.
"""

import json
import os
import random
from pathlib import Path
from urllib.parse import urlparse

import psycopg
from alembic import command
from alembic.config import Config

from rag_platform.adapters.embedders import HashEmbedder
from rag_platform.adapters.sql_index_writer import vector_literal

ROOT = Path(__file__).resolve().parents[1]
TENANT = {"acme": "bank-a", "globex": "bank-b"}
LABEL = {"staff": "public", "finance": "internal", "hr": "restricted-credit"}
FILLER_ROWS = {"bank-a": 2400, "bank-b": 600}
EMB = HashEmbedder()


def target_dsn() -> str:
    url = os.environ.get("PERF_DATABASE_URL") or os.environ.get("TEST_DATABASE_URL")
    if not url:
        raise SystemExit("perf: set PERF_DATABASE_URL (a local throwaway pgvector Postgres)")
    d = url.replace("postgresql+psycopg://", "postgresql://")
    if urlparse(d).hostname not in ("localhost", "127.0.0.1"):
        raise SystemExit("perf: refusing to wipe a non-local database")
    name = urlparse(d).path.lstrip("/")
    if not (any(k in name for k in ("perf", "test")) or os.environ.get("PERF_CONFIRM_WIPE") == "1"):
        raise SystemExit(
            f"perf: refusing to wipe database {name!r}: its name must contain 'perf' or 'test', "
            "or set PERF_CONFIRM_WIPE=1"
        )
    return d


def prepare(dsn: str) -> dict[str, int]:
    """Wipe, migrate and seed; returns row counts for the report header."""
    with psycopg.connect(dsn, autocommit=True) as c:
        # Constant DDL on the throwaway perf database.
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
        c.execute("DROP " + "SCHEMA public CASCADE")  # type: ignore[arg-type]
        c.execute("CREATE SCHEMA public")
        # Constant DDL on the throwaway perf database.
        # nosemgrep: python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
        c.execute("DROP " + "EXTENSION IF EXISTS vector CASCADE")  # type: ignore[arg-type]
    os.environ["DATABASE_URL"] = dsn.replace("postgresql://", "postgresql+psycopg://")
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    corpus = json.loads((ROOT / "evals" / "golden" / "corpus.yaml").read_text(encoding="utf-8"))
    rng = random.Random(7)  # noqa: S311
    with psycopg.connect(dsn) as c:
        c.execute(
            "INSERT INTO index_versions (index_version, embedding_model, chunker_version, status) "
            "VALUES ('v1', %s, 'c1', 'committed')",
            (EMB.model_id,),
        )
        c.execute("SELECT create_chunks_partition('v1')")
        c.execute("INSERT INTO index_alias (alias, index_version) VALUES ('live', 'v1')")
        docs: set[tuple[str, str, str]] = set()
        rows = [
            (
                TENANT[r["tenant"]], r["parent_id"], r["doc_id"], r["chunk_id"], r["text"],
                [LABEL[x] for x in r["labels"]], r["effective"], r["expires"],
                vector_literal(EMB._one(r["text"])),  # noqa: SLF001
            )
            for r in corpus["chunks"]
        ]  # fmt: skip
        for tenant, n in FILLER_ROWS.items():
            for i in range(n):
                v = vector_literal([rng.gauss(0, 1) for _ in range(384)])
                t = f"alpha{i} beta gamma filler row"
                rows.append(
                    (tenant, f"fp-{tenant}-{i}", f"fd-{tenant}-{i}", f"fc-{tenant}-{i}", t,
                     ["public"], "2024-01-01", None, v)
                )  # fmt: skip
        for tenant, pid, did, cid, text, labels, eff, exp, vec in rows:
            docs.add((tenant, did, ",".join(labels)))
            c.execute(
                "INSERT INTO parent_chunks (index_version, tenant_id, parent_id, doc_id, ordinal, "
                "text, token_count, acl_labels, doc_hash, span_start, span_end, effective_date, "
                "expires_date, chunker_version) "
                "VALUES ('v1',%s,%s,%s,0,%s,%s,%s,'h',0,%s,%s,%s,'c1')",
                (tenant, pid, did, text, len(text.split()), labels, len(text), eff, exp),
            )
            c.execute(
                "INSERT INTO chunks (chunk_id, index_version, tenant_id, doc_id, ordinal, text, "
                "span_start, span_end, acl_labels, effective_date, expires_date, embedding_model, "
                "chunker_version, embedding, parent_id) VALUES (%s,'v1',%s,%s,0,%s,0,%s,%s,%s,%s,"
                "%s,'c1',%s::vector,%s)",
                (cid, tenant, did, text, len(text), labels, eff, exp, EMB.model_id, vec, pid),
            )
        for tenant, did, labels in sorted(docs):
            c.execute(
                "INSERT INTO documents (doc_id, tenant_id, title, doc_hash, acl_labels) "
                "VALUES (%s,%s,%s,%s,%s::text[])",
                (did, tenant, f"Title {did}", f"h-{tenant}-{did}", "{" + labels + "}"),
            )
        c.execute("ANALYZE chunks")
        c.execute("ANALYZE parent_chunks")
        c.commit()
    return table_sizes(dsn)


def table_sizes(dsn: str) -> dict[str, int]:
    def one(c: psycopg.Connection, sql: str) -> int:
        row = c.execute(sql).fetchone()  # type: ignore[call-overload]
        return int(row[0] or 0) if row else 0

    with psycopg.connect(dsn) as c:
        return {
            "chunks": one(c, "SELECT count(*) FROM chunks"),
            "parents": one(c, "SELECT count(*) FROM parent_chunks"),
            "chunks_table_bytes": one(c, "SELECT pg_total_relation_size('chunks_v1')"),
            "hnsw_bytes": one(
                c,
                "SELECT coalesce(sum(pg_relation_size(c.oid)),0) FROM pg_class c "
                "JOIN pg_am a ON a.oid = c.relam WHERE a.amname = 'hnsw'",
            ),
        }


async def perf_pool(dsn: str) -> bool:
    """Open the app connection pool (ADR-0011) unless `PERF_DB_POOL=0`; the pool-off run is the
    per-call-connect baseline through the same code. Production-like: verify-on-release off."""
    if os.environ.get("PERF_DB_POOL", "1") == "0":
        return False
    from psycopg.conninfo import conninfo_to_dict  # noqa: PLC0415

    from rag_platform.adapters._pg import open_pool  # noqa: PLC0415
    from rag_platform.db_pool_settings import DbPoolSettings  # noqa: PLC0415

    user = str(conninfo_to_dict(dsn).get("user") or "")
    cfg = DbPoolSettings(db_pool_expected_user=user, db_pool_verify_on_release=False)
    return await open_pool(dsn, cfg)


def pool_label() -> str:
    if os.environ.get("PERF_DB_POOL", "1") == "0":
        return "off (one direct connection per call)"
    return "on (AsyncConnectionPool min 2, max 10)"
