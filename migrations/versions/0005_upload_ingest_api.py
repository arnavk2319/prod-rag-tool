"""Upload API: owner/title/labels on ingest_jobs, and idempotency_keys (ADR-0008).

Revision ID: 0005
Revises: 0004
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UP = (
    "ALTER TABLE ingest_jobs ADD COLUMN user_id text, ADD COLUMN title text, "
    "ADD COLUMN acl_labels text[] NOT NULL DEFAULT '{}'",
    """
CREATE TABLE idempotency_keys (
    tenant_id text NOT NULL,
    user_id text NOT NULL,
    idem_key text NOT NULL,
    fingerprint text NOT NULL,
    job_id text NOT NULL,
    doc_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, user_id, idem_key)
)
""",
    "ALTER TABLE idempotency_keys ENABLE ROW LEVEL SECURITY",
    """
CREATE POLICY tenant_isolation ON idempotency_keys
    USING (tenant_id = current_setting('app.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('app.tenant_id', true))
""",
    "GRANT SELECT, INSERT, DELETE ON idempotency_keys TO rag_app",
)
DOWN = (
    "DROP TABLE idempotency_keys",
    "ALTER TABLE ingest_jobs DROP COLUMN acl_labels, DROP COLUMN title, DROP COLUMN user_id",
)


def upgrade() -> None:
    for stmt in UP:
        op.execute(stmt)


def downgrade() -> None:
    for stmt in DOWN:
        op.execute(stmt)
