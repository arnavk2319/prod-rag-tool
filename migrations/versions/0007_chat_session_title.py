"""Add a nullable chat title; narrow rag_app's UPDATE on chat_sessions to that column.

Revision ID: 0007
Revises: 0006

`title` is NULL until a user renames the chat (the API shows "New chat" for NULL). The CHECK is the
same rule as the API: at least one non-whitespace character and at most 200 characters (the
contract's ChatUpdate bound). A nullable column without a default is a metadata-only change, so
existing rows are untouched and the table is not rewritten. RLS is unchanged. The app only ever
needs to rewrite the title, so table-level UPDATE becomes column-level UPDATE (title): the app role
can no longer rewrite tenant_id, user_id or created_at.
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE chat_sessions ADD COLUMN title text")
    op.execute(
        "ALTER TABLE chat_sessions ADD CONSTRAINT chat_sessions_title_valid "
        r"CHECK (title ~ '\S' AND char_length(title) <= 200)"
    )  # NULL passes a CHECK
    op.execute("REVOKE UPDATE ON chat_sessions FROM rag_app")
    op.execute("GRANT UPDATE (title) ON chat_sessions TO rag_app")


def downgrade() -> None:
    op.execute("REVOKE UPDATE (title) ON chat_sessions FROM rag_app")
    op.execute("GRANT UPDATE ON chat_sessions TO rag_app")
    op.execute("ALTER TABLE chat_sessions DROP CONSTRAINT chat_sessions_title_valid")
    op.execute("ALTER TABLE chat_sessions DROP COLUMN title")
