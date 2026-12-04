"""Event-driven investigations: data agents publish signed triggers; investigations record their origin.

Revision ID: 0009_agent_triggers
Revises: 0008_unanswered_investigations
"""

from __future__ import annotations

from alembic import op

revision = "0009_agent_triggers"
down_revision = "0008_unanswered_investigations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS agent_triggers (
            id               bigserial PRIMARY KEY,
            created_at       timestamptz NOT NULL DEFAULT now(),
            sender           text NOT NULL,
            kind             text NOT NULL,
            mmsi             bigint NOT NULL,
            anomaly_id       bigint,
            anomaly_type     text,
            severity         text,
            reason           text,
            envelope         jsonb NOT NULL,
            status           text NOT NULL DEFAULT 'pending'
                             CHECK (status IN ('pending', 'running', 'done', 'rejected', 'skipped', 'failed')),
            status_detail    text,
            investigation_id uuid,
            processed_at     timestamptz
        );
        CREATE UNIQUE INDEX IF NOT EXISTS agent_triggers_anomaly_uq ON agent_triggers (anomaly_id)
            WHERE anomaly_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS agent_triggers_pending_idx ON agent_triggers (id) WHERE status = 'pending';
        CREATE INDEX IF NOT EXISTS agent_triggers_created_idx ON agent_triggers (created_at DESC);
        ALTER TABLE investigations ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'analyst';
        ALTER TABLE investigations ADD COLUMN IF NOT EXISTS trigger_id bigint;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE investigations DROP COLUMN IF EXISTS trigger_id;
        ALTER TABLE investigations DROP COLUMN IF EXISTS origin;
        DROP TABLE IF EXISTS agent_triggers;
    """)
