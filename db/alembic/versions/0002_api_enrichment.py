"""Phase 3/4: photo lookups, public-source info, API users, search indexes.

Revision ID: 0002_api_enrichment
Revises: 0001_baseline
Create Date: 2026-11-05
"""

from __future__ import annotations

from alembic import op

revision = "0002_api_enrichment"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        r"""
        CREATE EXTENSION IF NOT EXISTS pg_trgm;

        -- Public-source identity (Wikidata): class name, pennant number, item id.
        ALTER TABLE vessels ADD COLUMN public_info jsonb;

        CREATE INDEX vessels_name_trgm_idx ON vessels USING gin (name gin_trgm_ops);
        CREATE INDEX vessels_call_sign_trgm_idx ON vessels USING gin (call_sign gin_trgm_ops);
        CREATE INDEX vessels_destination_trgm_idx ON vessels USING gin (destination gin_trgm_ops);
        CREATE INDEX vessel_latest_sog_idx ON vessel_latest (sog_knots);

        -- One row per (vessel, provider) attempt so the worker does not re-query
        -- external services for vessels that have no photo.
        CREATE TABLE vessel_photo_lookups (
            mmsi         integer NOT NULL,
            provider     text NOT NULL,
            imo          integer,
            attempted_at timestamptz NOT NULL DEFAULT now(),
            status       text NOT NULL CHECK (status IN ('found', 'not_found', 'error')),
            detail       text,
            PRIMARY KEY (mmsi, provider)
        );

        ALTER TABLE vessel_photos
            ADD COLUMN provider_ref text,
            ADD COLUMN cache_path text;
        CREATE UNIQUE INDEX vessel_photos_source_ref_idx ON vessel_photos (source, provider_ref, mmsi);

        CREATE TABLE api_users (
            username      text PRIMARY KEY,
            password_hash text NOT NULL,
            role          text NOT NULL CHECK (role IN ('viewer', 'analyst', 'admin')),
            disabled      boolean NOT NULL DEFAULT false,
            created_at    timestamptz NOT NULL DEFAULT now()
        );

        ALTER TABLE zones ADD COLUMN created_by text;
        CREATE INDEX ports_center_idx ON ports USING GIST (center);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS ports_center_idx;
        ALTER TABLE zones DROP COLUMN IF EXISTS created_by;
        DROP TABLE IF EXISTS api_users, vessel_photo_lookups;
        DROP INDEX IF EXISTS vessel_photos_source_ref_idx;
        ALTER TABLE vessel_photos DROP COLUMN IF EXISTS provider_ref, DROP COLUMN IF EXISTS cache_path;
        DROP INDEX IF EXISTS vessels_name_trgm_idx, vessels_call_sign_trgm_idx,
            vessels_destination_trgm_idx, vessel_latest_sog_idx;
        ALTER TABLE vessels DROP COLUMN IF EXISTS public_info;
        """
    )
