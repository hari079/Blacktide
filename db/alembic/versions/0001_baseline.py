"""Baseline schema: live AIS storage (Phase 2) + legacy tables used by the current API.

TimescaleDB is used when the extension is available (docker-compose ships
``timescale/timescaledb-ha`` which includes PostGIS). On plain PostGIS the same
tables are created without hypertables/compression and the density aggregates
become ordinary views, so the API keeps working.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-11-04
"""

from __future__ import annotations

import os

from alembic import op
from sqlalchemy import text

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def _has_timescale() -> bool:
    row = op.get_bind().execute(
        text("SELECT 1 FROM pg_available_extensions WHERE name = 'timescaledb'")
    ).first()
    return row is not None


CORE = r"""
CREATE EXTENSION IF NOT EXISTS postgis;

-- Position history -------------------------------------------------------
CREATE TABLE vessel_positions (
    mmsi                integer          NOT NULL,
    event_time          timestamptz      NOT NULL,
    received_at         timestamptz      NOT NULL,
    lat                 double precision NOT NULL,
    lon                 double precision NOT NULL,
    geom                geography(Point, 4326) NOT NULL,
    sog_knots           real,
    cog_degrees         real,
    heading_degrees     smallint,
    rot_deg_min         real,
    nav_status          smallint,
    position_accuracy   boolean,
    msg_type            text             NOT NULL,
    suspect_jump        boolean          NOT NULL DEFAULT false,
    implied_speed_knots real,
    is_late             boolean          NOT NULL DEFAULT false,
    region              text,
    source              text             NOT NULL
        CHECK (source IN ('aisstream', 'simulated', 'derived')),
    CONSTRAINT vessel_positions_dedup UNIQUE (mmsi, event_time, lat, lon)
);
CREATE INDEX vessel_positions_mmsi_time_idx ON vessel_positions (mmsi, event_time DESC);
CREATE INDEX vessel_positions_geom_idx ON vessel_positions USING GIST (geom);

-- Static / enriched vessel identity -------------------------------------
CREATE TABLE vessels (
    mmsi              integer PRIMARY KEY,
    imo               integer,
    name              text,
    call_sign         text,
    ship_type_code    smallint,
    ship_type_label   text,
    vessel_class      text CHECK (vessel_class IN
        ('cargo','tanker','passenger','fishing','tug','military','pleasure','sar','other')),
    flag_country      text,
    flag_iso2         char(2),
    flag_mid          smallint,
    station_kind      text,
    length_m          smallint,
    beam_m            smallint,
    dim_a             smallint,
    dim_b             smallint,
    dim_c             smallint,
    dim_d             smallint,
    draught_m         real,
    destination       text,
    eta               timestamptz,
    first_seen        timestamptz NOT NULL,
    last_seen         timestamptz NOT NULL,
    static_updated_at timestamptz,
    static_msg_type   text,
    photo_id          bigint,
    information_level text NOT NULL DEFAULT 'standard'
        CHECK (information_level IN ('standard', 'limited')),
    source            text NOT NULL DEFAULT 'aisstream'
);
CREATE INDEX vessels_imo_idx ON vessels (imo) WHERE imo IS NOT NULL;
CREATE INDEX vessels_name_idx ON vessels (lower(name));
CREATE INDEX vessels_class_idx ON vessels (vessel_class);
CREATE INDEX vessels_last_seen_idx ON vessels (last_seen DESC);

CREATE TABLE vessel_static_history (
    id             bigserial PRIMARY KEY,
    mmsi           integer NOT NULL,
    observed_at    timestamptz NOT NULL,
    received_at    timestamptz NOT NULL,
    msg_type       text NOT NULL,
    name           text,
    call_sign      text,
    imo            integer,
    ship_type_code smallint,
    length_m       smallint,
    beam_m         smallint,
    draught_m      real,
    destination    text,
    eta            timestamptz,
    source         text NOT NULL DEFAULT 'aisstream'
);
CREATE INDEX vessel_static_history_mmsi_idx
    ON vessel_static_history (mmsi, msg_type, observed_at DESC);

-- Latest position per MMSI (superset of the legacy table the API reads) ---
CREATE TABLE vessel_latest (
    mmsi                integer PRIMARY KEY,
    event_time          timestamptz NOT NULL,
    received_at         timestamptz,
    geom                geometry(Point, 4326) NOT NULL,
    lat                 double precision,
    lon                 double precision,
    sog_knots           double precision,
    cog_degrees         double precision,
    heading_degrees     smallint,
    rot_deg_min         real,
    nav_status          smallint,
    msg_type            text,
    suspect_jump        boolean NOT NULL DEFAULT false,
    region              text,
    vessel_type         text,
    source              text NOT NULL DEFAULT 'aisstream',
    updated_at          timestamptz NOT NULL
);
CREATE INDEX vessel_latest_geom_idx ON vessel_latest USING GIST (geom);
CREATE INDEX vessel_latest_event_time_idx ON vessel_latest (event_time DESC);

-- Photos (Phase 3) -------------------------------------------------------
CREATE TABLE vessel_photos (
    id            bigserial PRIMARY KEY,
    mmsi          integer,
    imo           integer,
    url           text NOT NULL,
    thumbnail_url text,
    source        text NOT NULL,
    license       text,
    attribution   text,
    fetched_at    timestamptz NOT NULL DEFAULT now(),
    verified      boolean NOT NULL DEFAULT false
);
CREATE INDEX vessel_photos_mmsi_idx ON vessel_photos (mmsi);
CREATE INDEX vessel_photos_imo_idx ON vessel_photos (imo);

-- Ports, zones, port calls ----------------------------------------------
CREATE TABLE ports (
    id         serial PRIMARY KEY,
    name       text NOT NULL,
    country    text,
    unlocode   text UNIQUE,
    geom       geography(MultiPolygon, 4326),
    center     geography(Point, 4326),
    source     text NOT NULL,
    source_ref text,
    license    text
);
CREATE INDEX ports_geom_idx ON ports USING GIST (geom);

CREATE TABLE zones (
    id          serial PRIMARY KEY,
    name        text NOT NULL,
    kind        text NOT NULL CHECK (kind IN ('port','anchorage','chokepoint','eez','user')),
    geom        geography(MultiPolygon, 4326) NOT NULL,
    owner       text,
    alert_rules jsonb NOT NULL DEFAULT '{}'::jsonb,
    source      text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX zones_geom_idx ON zones USING GIST (geom);

CREATE TABLE port_calls (
    id            bigserial PRIMARY KEY,
    mmsi          integer NOT NULL,
    port_id       integer REFERENCES ports (id),
    arrival       timestamptz NOT NULL,
    departure     timestamptz,
    dwell_minutes real,
    method        text NOT NULL,
    source        text NOT NULL DEFAULT 'derived'
);
CREATE INDEX port_calls_mmsi_idx ON port_calls (mmsi, arrival DESC);
CREATE INDEX port_calls_port_idx ON port_calls (port_id, arrival DESC);

-- Explainable anomalies and cached analytics ----------------------------
CREATE TABLE anomalies (
    id           bigserial PRIMARY KEY,
    mmsi         integer NOT NULL,
    type         text NOT NULL,
    severity     text NOT NULL CHECK (severity IN ('info','low','medium','high','critical')),
    score        real,
    detected_at  timestamptz NOT NULL DEFAULT now(),
    window_start timestamptz NOT NULL,
    window_end   timestamptz NOT NULL,
    evidence     jsonb NOT NULL,
    method       text NOT NULL,
    status       text NOT NULL DEFAULT 'open',
    source       text NOT NULL DEFAULT 'derived',
    CHECK (jsonb_typeof(evidence) = 'object' AND evidence <> '{}'::jsonb)
);
CREATE INDEX anomalies_mmsi_idx ON anomalies (mmsi, detected_at DESC);
CREATE INDEX anomalies_type_idx ON anomalies (type, detected_at DESC);

CREATE TABLE analytics_snapshots (
    mmsi        integer NOT NULL,
    "window"    text NOT NULL,
    computed_at timestamptz NOT NULL,
    metrics     jsonb NOT NULL,
    method      text NOT NULL,
    PRIMARY KEY (mmsi, "window")
);

-- Ingestion bookkeeping --------------------------------------------------
CREATE TABLE ais_rejects (
    received_at timestamptz NOT NULL,
    event_time  timestamptz,
    mmsi        integer,
    msg_type    text NOT NULL,
    reason      text NOT NULL,
    detail      text,
    raw         jsonb
);
CREATE INDEX ais_rejects_reason_idx ON ais_rejects (reason, received_at DESC);

CREATE TABLE ingestion_status (
    instance   text PRIMARY KEY,
    source     text NOT NULL,
    regions    jsonb NOT NULL,
    snapshot   jsonb NOT NULL,
    updated_at timestamptz NOT NULL
);

-- Append-only, hash-chained audit log -----------------------------------
CREATE TABLE audit_log (
    id        bigserial PRIMARY KEY,
    ts        timestamptz NOT NULL DEFAULT clock_timestamp(),
    actor     text NOT NULL,
    action    text NOT NULL,
    entity    text,
    entity_id text,
    details   jsonb NOT NULL DEFAULT '{}'::jsonb,
    prev_hash text,
    hash      text NOT NULL
);

CREATE FUNCTION audit_log_chain() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('audit_log'));
    SELECT hash INTO NEW.prev_hash FROM audit_log ORDER BY id DESC LIMIT 1;
    NEW.hash := encode(sha256(convert_to(
        coalesce(NEW.prev_hash, '') || '|' || NEW.ts::text || '|' || NEW.actor || '|' ||
        NEW.action || '|' || coalesce(NEW.entity, '') || '|' || coalesce(NEW.entity_id, '') ||
        '|' || NEW.details::text, 'UTF8')), 'hex');
    RETURN NEW;
END $$;

CREATE FUNCTION audit_log_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END $$;

CREATE TRIGGER audit_log_chain BEFORE INSERT ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_chain();
CREATE TRIGGER audit_log_no_update BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION audit_log_immutable();

-- Track simplification for long routes ----------------------------------
CREATE FUNCTION vessel_track_simplified(
    p_mmsi integer, p_from timestamptz, p_to timestamptz,
    p_tolerance_deg double precision DEFAULT 0.0005
) RETURNS geometry LANGUAGE sql STABLE AS $$
    SELECT ST_SimplifyPreserveTopology(ST_MakeLine(geom::geometry ORDER BY event_time), p_tolerance_deg)
    FROM vessel_positions
    WHERE mmsi = p_mmsi AND event_time >= p_from AND event_time < p_to
$$;

-- Legacy tables still read by services/api/main.py ----------------------
CREATE TABLE ais_event_clean (
    event_id        text PRIMARY KEY,
    source          text NOT NULL,
    mmsi            integer NOT NULL,
    event_time      timestamptz NOT NULL,
    ingested_at     timestamptz NOT NULL,
    geom            geometry(Point, 4326) NOT NULL,
    sog_knots       double precision,
    cog_degrees     double precision,
    heading_degrees integer,
    nav_status      text,
    vessel_type     text
);
CREATE INDEX ais_event_clean_mmsi_event_time_idx ON ais_event_clean (mmsi, event_time DESC);

CREATE TABLE vessel_track_point (
    event_id    text PRIMARY KEY,
    mmsi        integer NOT NULL,
    event_time  timestamptz NOT NULL,
    geom        geometry(Point, 4326) NOT NULL,
    sog_knots   double precision,
    cog_degrees double precision
);
CREATE INDEX vessel_track_point_mmsi_event_time_idx ON vessel_track_point (mmsi, event_time);

CREATE TABLE anomaly (
    id           bigserial PRIMARY KEY,
    mmsi         integer NOT NULL,
    event_time   timestamptz NOT NULL,
    anomaly_type text NOT NULL,
    severity     text NOT NULL,
    explanation  text NOT NULL,
    geom         geometry(Point, 4326),
    evidence_json jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX anomaly_mmsi_event_time_idx ON anomaly (mmsi, event_time);

CREATE TABLE window_metric (
    window_start    timestamptz NOT NULL,
    window_end      timestamptz NOT NULL,
    metric_name     text NOT NULL,
    dimensions_json jsonb NOT NULL,
    value           double precision NOT NULL,
    PRIMARY KEY (window_start, window_end, metric_name, dimensions_json)
);
"""

TIMESCALE = r"""
CREATE EXTENSION IF NOT EXISTS timescaledb;
SELECT create_hypertable('vessel_positions', 'event_time', chunk_time_interval => interval '1 day');
ALTER TABLE vessel_positions SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'mmsi',
    timescaledb.compress_orderby = 'event_time DESC'
);
SELECT add_compression_policy('vessel_positions', interval '7 days');
SELECT create_hypertable('ais_rejects', 'received_at', chunk_time_interval => interval '1 day');
SELECT add_retention_policy('ais_rejects', interval '30 days');
"""

DENSITY_SELECT = """
    SELECT {bucket} AS bucket,
           floor(lat * 10) / 10 AS cell_lat,
           floor(lon * 10) / 10 AS cell_lon,
           count(*) AS positions,
           avg(sog_knots) AS mean_sog_knots
    FROM vessel_positions
    GROUP BY 1, 2, 3
"""


def upgrade() -> None:
    timescale = _has_timescale()
    op.execute(CORE)
    if not timescale:
        for name, unit in (("traffic_density_1m", "minute"), ("traffic_density_1h", "hour")):
            op.execute(
                f"CREATE VIEW {name} AS "
                + DENSITY_SELECT.format(bucket=f"date_trunc('{unit}', event_time)")
            )
        return

    op.execute(TIMESCALE)
    retention_days = os.environ.get("POSITION_RETENTION_DAYS")
    if retention_days:
        op.execute(
            f"SELECT add_retention_policy('vessel_positions', interval '{int(retention_days)} days')"
        )
    # Continuous aggregates cannot be created inside a transaction.
    with op.get_context().autocommit_block():
        for name, width, start, end, every in (
            ("traffic_density_1m", "1 minute", "2 hours", "1 minute", "1 minute"),
            ("traffic_density_1h", "1 hour", "3 days", "1 hour", "30 minutes"),
        ):
            op.execute(
                f"CREATE MATERIALIZED VIEW {name} WITH (timescaledb.continuous, "
                "timescaledb.materialized_only = false) AS "
                + DENSITY_SELECT.format(bucket=f"time_bucket('{width}', event_time)")
                + " WITH NO DATA"
            )
            op.execute(
                f"SELECT add_continuous_aggregate_policy('{name}', start_offset => interval '{start}', "
                f"end_offset => interval '{end}', schedule_interval => interval '{every}')"
            )


def downgrade() -> None:
    op.execute(
        """
        DROP MATERIALIZED VIEW IF EXISTS traffic_density_1h CASCADE;
        DROP MATERIALIZED VIEW IF EXISTS traffic_density_1m CASCADE;
        DROP VIEW IF EXISTS traffic_density_1h, traffic_density_1m;
        DROP FUNCTION IF EXISTS vessel_track_simplified(integer, timestamptz, timestamptz, double precision);
        DROP TABLE IF EXISTS audit_log, ingestion_status, ais_rejects, analytics_snapshots, anomalies,
            port_calls, zones, ports, vessel_photos, vessel_latest, vessel_static_history, vessels,
            vessel_positions, ais_event_clean, vessel_track_point, anomaly, window_metric CASCADE;
        DROP FUNCTION IF EXISTS audit_log_chain(), audit_log_immutable();
        """
    )
