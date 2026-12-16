"""Alternate names of places ("San Miguel de Cozumel" for Cozumel), from GeoNames.

Revision ID: 0012_place_names
Revises: 0011_places
"""

from __future__ import annotations

from alembic import op

revision = "0012_place_names"
down_revision = "0011_places"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE IF NOT EXISTS place_names (
            place_id integer NOT NULL REFERENCES places (id) ON DELETE CASCADE,
            name     text NOT NULL,             -- lower case
            PRIMARY KEY (name, place_id)
        )""")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS place_names")
