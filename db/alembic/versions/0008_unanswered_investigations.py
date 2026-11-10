"""Investigations can end as 'unanswered': the question asks for something no grounded tool can check.

Revision ID: 0008_unanswered_investigations
Revises: 0007_investigations
"""

from __future__ import annotations

from alembic import op

revision = "0008_unanswered_investigations"
down_revision = "0007_investigations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE investigations DROP CONSTRAINT IF EXISTS investigations_status_check;
        ALTER TABLE investigations ADD CONSTRAINT investigations_status_check
            CHECK (status IN ('running', 'validated', 'blocked', 'failed', 'unanswered'));
        CREATE INDEX IF NOT EXISTS audit_log_agent_idx ON audit_log (id DESC) WHERE actor LIKE 'agent:%';
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX IF EXISTS audit_log_agent_idx;
        UPDATE investigations SET status = 'failed', error = coalesce(error, 'unanswered')
            WHERE status = 'unanswered';
        ALTER TABLE investigations DROP CONSTRAINT IF EXISTS investigations_status_check;
        ALTER TABLE investigations ADD CONSTRAINT investigations_status_check
            CHECK (status IN ('running', 'validated', 'blocked', 'failed'));
    """)
