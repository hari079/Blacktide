"""Alembic environment. Migrations are raw SQL; no ORM metadata is used."""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool

from ingest.config import get_ingest_settings


def _url() -> str:
    url = context.get_x_argument(as_dictionary=True).get("url") or get_ingest_settings().database_url
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def run_migrations_offline() -> None:
    context.configure(url=_url(), literal_binds=True, transaction_per_migration=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(_url(), poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
