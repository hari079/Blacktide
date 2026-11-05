"""Index for the realtime change feed (polls vessel_latest by updated_at).

Revision ID: 0004_realtime
Revises: 0003_anomaly_geom
Create Date: 2026-11-05
"""

from __future__ import annotations

from alembic import op

revision = "0004_realtime"
down_revision = "0003_anomaly_geom"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE INDEX vessel_latest_updated_at_idx ON vessel_latest (updated_at)")
    op.execute("CREATE INDEX anomalies_detected_at_idx ON anomalies (detected_at)")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS vessel_latest_updated_at_idx, anomalies_detected_at_idx")
