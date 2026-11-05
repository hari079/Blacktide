"""Location on anomalies so the global feed can filter by bbox.

Revision ID: 0003_anomaly_geom
Revises: 0002_api_enrichment
Create Date: 2026-11-05
"""

from __future__ import annotations

from alembic import op

revision = "0003_anomaly_geom"
down_revision = "0002_api_enrichment"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE anomalies ADD COLUMN geom geography(Point, 4326);
        CREATE INDEX anomalies_geom_idx ON anomalies USING GIST (geom);
        CREATE INDEX anomalies_severity_idx ON anomalies (severity, detected_at DESC);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS anomalies_severity_idx, anomalies_geom_idx;
        ALTER TABLE anomalies DROP COLUMN IF EXISTS geom;
        """
    )
