"""Phase 6: baselines, voyages, analytics run log, anomaly de-duplication.

Revision ID: 0005_analytics_engine
Revises: 0004_realtime
Create Date: 2026-11-05
"""

from __future__ import annotations

from alembic import op

revision = "0005_analytics_engine"
down_revision = "0004_realtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        r"""
        -- One detector finding is stored once, however often the worker re-scans the window.
        ALTER TABLE anomalies ADD COLUMN dedupe_key text;
        CREATE UNIQUE INDEX anomalies_dedupe_idx ON anomalies (dedupe_key) WHERE dedupe_key IS NOT NULL;
        ALTER TABLE anomalies ADD COLUMN status_note text;
        ALTER TABLE anomalies ADD COLUMN status_by text;
        ALTER TABLE anomalies ADD COLUMN status_at timestamptz;
        ALTER TABLE anomalies DROP CONSTRAINT IF EXISTS anomalies_status_check;
        ALTER TABLE anomalies ADD CONSTRAINT anomalies_status_check
            CHECK (status IN ('open', 'acknowledged', 'dismissed', 'confirmed'));

        -- Distribution baselines per vessel class and area, with sample size.
        CREATE TABLE baselines (
            metric       text NOT NULL,
            vessel_class text NOT NULL,          -- class or 'all'
            area         text NOT NULL,          -- region id or 'all'
            n            bigint NOT NULL,
            vessels      integer NOT NULL,
            p50          double precision,
            p90          double precision,
            p95          double precision,
            p99          double precision,
            p999         double precision,
            mean         double precision,
            window_days  real NOT NULL,
            computed_at  timestamptz NOT NULL,
            method       text NOT NULL,
            PRIMARY KEY (metric, vessel_class, area)
        );

        -- "Typical routes": traffic density per class on a 0.1 deg grid.
        CREATE TABLE class_density (
            vessel_class text NOT NULL,
            cell_lat     double precision NOT NULL,
            cell_lon     double precision NOT NULL,
            positions    bigint NOT NULL,
            vessels      integer NOT NULL,
            computed_at  timestamptz NOT NULL,
            PRIMARY KEY (vessel_class, cell_lat, cell_lon)
        );

        CREATE TABLE voyages (
            id                bigserial PRIMARY KEY,
            mmsi              integer NOT NULL,
            start_time        timestamptz NOT NULL,
            end_time          timestamptz NOT NULL,
            origin_port_id    integer REFERENCES ports (id),
            destination_port_id integer REFERENCES ports (id),
            distance_nm       real NOT NULL,
            duration_min      real NOT NULL,
            avg_sog_knots     real,
            max_sog_knots     real,
            fixes             integer NOT NULL,
            started_by        text NOT NULL,
            ended_by          text NOT NULL,
            complete          boolean NOT NULL,
            method            text NOT NULL,
            computed_at       timestamptz NOT NULL DEFAULT now(),
            UNIQUE (mmsi, start_time)
        );
        CREATE INDEX voyages_mmsi_idx ON voyages (mmsi, start_time DESC);

        ALTER TABLE port_calls ADD COLUMN kind text;
        ALTER TABLE port_calls ADD COLUMN evidence jsonb;
        CREATE UNIQUE INDEX port_calls_dedupe_idx ON port_calls (mmsi, port_id, arrival);

        CREATE TABLE analytics_runs (
            id          bigserial PRIMARY KEY,
            job         text NOT NULL,
            started_at  timestamptz NOT NULL,
            finished_at timestamptz,
            vessels     integer,
            created     jsonb NOT NULL DEFAULT '{}'::jsonb,
            suppressed  jsonb NOT NULL DEFAULT '{}'::jsonb,
            error       text
        );
        CREATE INDEX analytics_runs_job_idx ON analytics_runs (job, started_at DESC);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS analytics_runs, voyages, class_density, baselines;
        DROP INDEX IF EXISTS port_calls_dedupe_idx;
        ALTER TABLE port_calls DROP COLUMN IF EXISTS kind, DROP COLUMN IF EXISTS evidence;
        ALTER TABLE anomalies DROP CONSTRAINT IF EXISTS anomalies_status_check;
        DROP INDEX IF EXISTS anomalies_dedupe_idx;
        ALTER TABLE anomalies DROP COLUMN IF EXISTS dedupe_key, DROP COLUMN IF EXISTS status_note,
            DROP COLUMN IF EXISTS status_by, DROP COLUMN IF EXISTS status_at;
        """
    )
