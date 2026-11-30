"""Refuse an empty tenant_id on every tenant-scoped table; narrow rag_app's UPDATE on index_alias.

Revision ID: 0006
Revises: 0005

Each CHECK is added NOT VALID and then VALIDATEd in this migration, so a database that already
holds a row with tenant_id = '' fails the upgrade loudly (nothing is changed: DDL is transactional).
The alias swap (`INSERT ... ON CONFLICT DO UPDATE`) only rewrites three columns, so rag_app keeps
table-level SELECT and INSERT and gets column-level UPDATE on exactly those columns.
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

TENANT_TABLES = (
    "documents",
    "raw_objects",
    "ingest_jobs",
    "quarantine_items",
    "chunks",
    "parent_chunks",
    "chat_sessions",
    "chat_messages",
    "request_traces",
    "policy_documents",
    "idempotency_keys",
    "audit_log",  # tenant_id is nullable (system events); NULL passes the check
)
ALIAS_COLS = "index_version, previous_version, updated_at"


def _name(table: str) -> str:
    return f"{table}_tenant_id_not_empty"


def upgrade() -> None:
    for t in TENANT_TABLES:
        # Identifiers are module constants, no user input.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
        op.execute(f"ALTER TABLE {t} ADD CONSTRAINT {_name(t)} CHECK (tenant_id <> '') NOT VALID")
        # Identifiers are module constants, no user input.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
        op.execute(f"ALTER TABLE {t} VALIDATE CONSTRAINT {_name(t)}")
    op.execute("REVOKE UPDATE ON index_alias FROM rag_app")
    # Identifiers are module constants, no user input.
    # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
    op.execute(f"GRANT UPDATE ({ALIAS_COLS}) ON index_alias TO rag_app")


def downgrade() -> None:
    # Identifiers are module constants, no user input.
    # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
    op.execute(f"REVOKE UPDATE ({ALIAS_COLS}) ON index_alias FROM rag_app")
    op.execute("GRANT UPDATE ON index_alias TO rag_app")
    for t in reversed(TENANT_TABLES):
        # Identifiers are module constants, no user input.
        # nosemgrep: python.lang.security.audit.formatted-sql-query.formatted-sql-query, python.sqlalchemy.security.sqlalchemy-execute-raw-query.sqlalchemy-execute-raw-query  # noqa: E501
        op.execute(f"ALTER TABLE {t} DROP CONSTRAINT {_name(t)}")
