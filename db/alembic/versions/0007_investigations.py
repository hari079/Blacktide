"""Phase 8: grounded investigations with independent validation.

Revision ID: 0007_investigations
Revises: 0006_risk_scores
Create Date: 2026-11-05
"""

from __future__ import annotations

from alembic import op

revision = "0007_investigations"
down_revision = "0006_risk_scores"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE investigations (
            id           uuid PRIMARY KEY,
            created_by   text NOT NULL,
            question     text,
            mmsi         integer[],
            window_name  text NOT NULL,
            status       text NOT NULL CHECK (status IN ('running', 'validated', 'blocked', 'failed')),
            report       jsonb,
            validation   jsonb,
            trace        jsonb NOT NULL DEFAULT '[]'::jsonb,
            error        text,
            created_at   timestamptz NOT NULL DEFAULT now(),
            completed_at timestamptz
        );
        CREATE INDEX investigations_created_idx ON investigations (created_at DESC);
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS investigations")
