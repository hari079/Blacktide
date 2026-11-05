"""Phase 7: fused risk scores (latest + history).

Revision ID: 0006_risk_scores
Revises: 0005_analytics_engine
Create Date: 2026-11-05
"""

from __future__ import annotations

from alembic import op

revision = "0006_risk_scores"
down_revision = "0005_analytics_engine"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE risk_scores (
            mmsi           integer PRIMARY KEY,
            computed_at    timestamptz NOT NULL,
            risk_score     real NOT NULL CHECK (risk_score BETWEEN 0 AND 1),
            level          text NOT NULL CHECK (level IN ('NOMINAL', 'WARNING', 'CRITICAL')),
            contributions  jsonb NOT NULL,
            thresholds     jsonb NOT NULL,
            model_versions jsonb NOT NULL,
            window_end     timestamptz,
            method         text NOT NULL
        );
        CREATE INDEX risk_scores_level_idx ON risk_scores (level, risk_score DESC);

        CREATE TABLE risk_history (
            mmsi          integer NOT NULL,
            computed_at   timestamptz NOT NULL,
            risk_score    real NOT NULL,
            level         text NOT NULL,
            contributions jsonb NOT NULL,
            PRIMARY KEY (mmsi, computed_at)
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS risk_history, risk_scores")
