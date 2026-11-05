"""Shared async connection pool for ``/api/v1``."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from services.api.v1.config import get_api_settings

_pool: AsyncConnectionPool[AsyncConnection[dict[str, Any]]] | None = None


async def open_pool(dsn: str | None = None) -> None:
    global _pool
    if _pool is not None:
        return
    settings = get_api_settings()
    _pool = AsyncConnectionPool(
        dsn or settings.database_url,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        kwargs={"row_factory": dict_row, "autocommit": True},
        connection_class=AsyncConnection[dict[str, Any]],
        open=False,
    )
    await _pool.open(wait=True, timeout=10)


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def get_conn() -> AsyncIterator[AsyncConnection[dict[str, Any]]]:
    """FastAPI dependency yielding a pooled autocommit connection (dict rows)."""
    if _pool is None:
        await open_pool()
    assert _pool is not None
    async with _pool.connection() as conn:
        yield conn


@asynccontextmanager
async def pool_connection() -> AsyncIterator[AsyncConnection[dict[str, Any]]]:
    """Pooled connection outside FastAPI dependency injection (e.g. WebSocket handlers)."""
    if _pool is None:
        await open_pool()
    assert _pool is not None
    async with _pool.connection() as conn:
        yield conn


async def fetch_all(conn: AsyncConnection[dict[str, Any]], sql: str, params: Any = None) -> list[dict[str, Any]]:
    async with conn.cursor() as cur:
        await cur.execute(sql, params)
        return await cur.fetchall()


async def fetch_one(conn: AsyncConnection[dict[str, Any]], sql: str, params: Any = None) -> dict[str, Any] | None:
    async with conn.cursor() as cur:
        await cur.execute(sql, params)
        return await cur.fetchone()
