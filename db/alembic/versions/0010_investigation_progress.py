"""Live progress of a running investigation: the plan, each task's state and its current tool step.

Revision ID: 0010_investigation_progress
Revises: 0009_agent_triggers
"""

from __future__ import annotations

from alembic import op

revision = "0010_investigation_progress"
down_revision = "0009_agent_triggers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE investigations ADD COLUMN IF NOT EXISTS progress jsonb")


def downgrade() -> None:
    op.execute("ALTER TABLE investigations DROP COLUMN IF EXISTS progress")
