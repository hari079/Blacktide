"""Named places (towns and cities) from GeoNames, so questions can ask about the sea near a place.

Revision ID: 0011_places
Revises: 0010_investigation_progress
"""

from __future__ import annotations

from alembic import op

revision = "0011_places"
down_revision = "0010_investigation_progress"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS places (
            id           integer PRIMARY KEY,          -- GeoNames id
            name         text NOT NULL,
            ascii        text NOT NULL,
            country      text NOT NULL,                -- ISO 3166 alpha-2
            country_name text,
            admin1       text,                         -- province / state name
            population   integer NOT NULL DEFAULT 0,
            lat          double precision NOT NULL,
            lon          double precision NOT NULL,
            geom         geography(Point, 4326) NOT NULL
        )""")
    op.execute("CREATE INDEX IF NOT EXISTS places_ascii_idx ON places (lower(ascii))")
    op.execute("CREATE INDEX IF NOT EXISTS places_name_idx ON places (lower(name))")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS places")
