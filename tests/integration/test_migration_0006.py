"""Migration 0006: empty tenant_id refused on every tenant table; narrow index_alias grant."""

import psycopg
import pytest
from alembic import command
from pg_helpers import add_parent, vec
from psycopg import errors
from sqlalchemy import exc as sa_exc
from test_policy_tables import _cfg, dsn

__all__ = ["dsn"]

pytestmark = pytest.mark.integration

PID = "00000000-0000-0000-0000-000000000001"
POLICY = (
    "INSERT INTO pipeline_policies (policy_id, policy_hash, ingest_run_id, index_version,"
    "change_kind, change_reason, embedder_id, embedder_version, embedder_dim, chunker_version,"
    "chunk_tokens, chunk_overlap, redaction_rules_version, prompt_version, generator_chain_ref,"
    "declared_by) VALUES ('00000000-0000-0000-0000-000000000001', repeat('a',64), 'r', 'v1',"
    "'corpus_only', 'why', 'e', '1', 384, 'c1', 100, 10, 'r1', 'p1', 'g', 'u')"
)
# one INSERT per table; the tenant is the single %s
INSERTS = {
    "documents": "INSERT INTO documents (doc_id,tenant_id,title,doc_hash) VALUES ('d',%s,'t','h')",
    "raw_objects": "INSERT INTO raw_objects (sha256,tenant_id,mime,size,content) "
    "VALUES ('k',%s,'text/plain',1,'x')",
    "ingest_jobs": "INSERT INTO ingest_jobs (job_id,tenant_id) VALUES ('k',%s)",
    "quarantine_items": "INSERT INTO quarantine_items (item_id,tenant_id,reason) "
    "VALUES ('k',%s,'r')",
    "chat_sessions": "INSERT INTO chat_sessions (session_id,tenant_id,user_id) VALUES ('k',%s,'u')",
    "chat_messages": "INSERT INTO chat_messages (message_id,session_id,tenant_id,role,content) "
    "VALUES ('k','s',%s,'user','hi')",
    "request_traces": "INSERT INTO request_traces (trace_id,tenant_id,outcome) "
    "VALUES ('k',%s,'ok')",
    "policy_documents": "INSERT INTO policy_documents (policy_id,tenant_id,doc_id,doc_version,"
    "doc_hash) VALUES ('00000000-0000-0000-0000-000000000001',%s,'d',1,'h')",
    "idempotency_keys": "INSERT INTO idempotency_keys (tenant_id,user_id,idem_key,fingerprint,"
    "job_id,doc_id) VALUES (%s,'u','k','f','j','d')",
    "audit_log": "INSERT INTO audit_log (tenant_id,actor,action) VALUES (%s,'a','x')",
    "parent_chunks": "",  # via helper
    "chunks": "INSERT INTO chunks (chunk_id,index_version,tenant_id,doc_id,ordinal,text,"
    "span_start,span_end,acl_labels,effective_date,embedding_model,chunker_version,embedding,parent_id)"
    " VALUES ('c1','v1',%s,'d',0,'t',0,1,'{a}',current_date,'m','c1',%s::vector,'p1')",
}
TABLES = list(INSERTS)
ALIAS_PRIVS = (
    "SELECT privilege_type FROM information_schema.table_privileges "
    "WHERE grantee='rag_app' AND table_name='index_alias'"
)
CONSTRAINTS = "SELECT count(*) FROM pg_constraint WHERE conname LIKE '%_tenant_id_not_empty'"


def _versions(c: psycopg.Connection, *names: str) -> None:
    for v in names:
        c.execute(
            "INSERT INTO index_versions (index_version, embedding_model, chunker_version) "
            "VALUES (%s,'m','c1')",
            (v,),
        )


def _insert(c: psycopg.Connection, table: str, tenant: str) -> None:
    if table == "parent_chunks":
        add_parent(c, tenant, "p1")
    elif table == "chunks":
        c.execute(INSERTS[table], (tenant, vec()))  # type: ignore[arg-type]
    else:
        c.execute(INSERTS[table], (tenant,))  # type: ignore[arg-type]


@pytest.mark.parametrize("table", TABLES)
def test_empty_tenant_refused_and_constraint_validated(dsn: str, table: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        _versions(c, "v1")
        c.execute("SELECT create_chunks_partition('v1')")
        c.execute(
            "INSERT INTO chat_sessions (session_id,tenant_id,user_id) VALUES ('s','acme','u')"
        )
        c.execute(POLICY)  # type: ignore[arg-type]
        row = c.execute(
            "SELECT convalidated FROM pg_constraint WHERE conrelid = %s::regclass AND conname = %s",
            (table, f"{table}_tenant_id_not_empty"),
        ).fetchone()
        assert row == (True,)
        with pytest.raises(errors.CheckViolation, match="tenant_id_not_empty"):
            _insert(c, table, "")
        _insert(c, table, "acme")  # the same statement with a real tenant succeeds


def _app(d: str) -> psycopg.Connection:
    c = psycopg.connect(d, autocommit=True)
    c.execute("SET ROLE rag_app")
    return c


def test_rag_app_alias_grant_is_minimal(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as c:
        _versions(c, "v1", "v2")
    swap = (
        "INSERT INTO index_alias (alias, index_version, previous_version, updated_at) "
        "VALUES ('live', %s, %s, now()) ON CONFLICT (alias) DO UPDATE SET "
        "index_version = EXCLUDED.index_version, previous_version = EXCLUDED.previous_version, "
        "updated_at = now()"
    )
    with _app(dsn) as c:
        c.execute(swap, ("v1", None))  # type: ignore[arg-type]
        c.execute(swap, ("v2", "v1"))  # type: ignore[arg-type]
        c.execute("UPDATE index_alias SET index_version = 'v1' WHERE alias = 'live'")
        assert c.execute("SELECT index_version FROM index_alias").fetchone() == ("v1",)
    for forbidden in (
        "UPDATE index_alias SET alias = 'live'",
        "DELETE " + "FROM index_alias",
        "TRUNCATE " + "index_alias",
    ):
        with _app(dsn) as c, pytest.raises(errors.InsufficientPrivilege):
            c.execute(forbidden)  # type: ignore[arg-type]
    with psycopg.connect(dsn, autocommit=True) as c:
        # table-level: SELECT and INSERT only; UPDATE exists only per column
        assert {r[0] for r in c.execute(ALIAS_PRIVS)} == {"SELECT", "INSERT"}  # type: ignore[arg-type]


def test_upgrade_downgrade_upgrade(dsn: str) -> None:
    command.downgrade(_cfg(), "0005")
    with psycopg.connect(dsn, autocommit=True) as c:
        assert c.execute(CONSTRAINTS).fetchone() == (0,)  # type: ignore[arg-type]
        c.execute("INSERT INTO ingest_jobs (job_id,tenant_id) VALUES ('k','')")  # allowed again
        assert {r[0] for r in c.execute(ALIAS_PRIVS)} == {  # type: ignore[arg-type]
            "SELECT",
            "INSERT",
            "UPDATE",
        }
        c.execute("UPDATE ingest_jobs SET tenant_id = 'fixed'")
    command.upgrade(_cfg(), "head")
    with psycopg.connect(dsn, autocommit=True) as c:
        assert {r[0] for r in c.execute(ALIAS_PRIVS)} == {"SELECT", "INSERT"}  # type: ignore[arg-type]
        with pytest.raises(errors.CheckViolation):
            c.execute("UPDATE ingest_jobs SET tenant_id = ''")


def test_upgrade_fails_loudly_on_existing_empty_tenant(dsn: str) -> None:
    command.downgrade(_cfg(), "0005")
    with psycopg.connect(dsn, autocommit=True) as c:
        c.execute("INSERT INTO ingest_jobs (job_id,tenant_id) VALUES ('k','')")
    with pytest.raises(sa_exc.IntegrityError, match="ingest_jobs_tenant_id_not_empty"):
        command.upgrade(_cfg(), "head")
    with psycopg.connect(dsn, autocommit=True) as c:  # rolled back: still at 0005
        assert c.execute("SELECT version_num FROM alembic_version").fetchone() == ("0005",)
        assert c.execute(CONSTRAINTS).fetchone() == (0,)  # type: ignore[arg-type]
