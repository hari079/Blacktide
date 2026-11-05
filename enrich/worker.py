"""Enrichment worker: photo + public-source lookups, outside the API request path.

``python -m enrich`` loops over recently seen vessels that have an IMO and no
photo yet, queries providers at most ~1 request/s, caches thumbnails on disk and
records every attempt in ``vessel_photo_lookups`` (no re-query for 30 days after
"not found", 1 day after an error). Consecutive errors open a circuit breaker.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import httpx
import psycopg
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from enrich.photos import PhotoCandidate, VesselRef
from enrich.wikimedia import WikimediaProvider
from ship_analytics.logging import configure_logging, get_logger

logger = get_logger("enrich.worker")

PENDING = """
SELECT v.mmsi, v.imo, v.name, v.vessel_class, v.ship_type_code
FROM vessels v
WHERE v.photo_id IS NULL
  AND (v.imo IS NOT NULL OR %(name_lookup)s AND v.name IS NOT NULL)
  AND NOT EXISTS (
      SELECT 1 FROM vessel_photo_lookups l
      WHERE l.mmsi = v.mmsi AND l.provider = %(provider)s
        AND (l.status = 'found'
             OR (l.status = 'not_found' AND l.attempted_at > now() - interval '30 days')
             OR (l.status = 'error' AND l.attempted_at > now() - interval '1 day')))
ORDER BY v.last_seen DESC
LIMIT %(limit)s
"""

RECORD = """
INSERT INTO vessel_photo_lookups (mmsi, provider, imo, attempted_at, status, detail)
VALUES (%s, %s, %s, now(), %s, %s)
ON CONFLICT (mmsi, provider) DO UPDATE SET imo = EXCLUDED.imo, attempted_at = now(),
    status = EXCLUDED.status, detail = EXCLUDED.detail
"""

SAVE_PHOTO = """
INSERT INTO vessel_photos (mmsi, imo, url, thumbnail_url, source, license, attribution,
                           verified, provider_ref, cache_path)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (source, provider_ref, mmsi) DO UPDATE SET url = EXCLUDED.url,
    thumbnail_url = EXCLUDED.thumbnail_url, license = EXCLUDED.license,
    attribution = EXCLUDED.attribution, fetched_at = now(), cache_path = EXCLUDED.cache_path
RETURNING id
"""


class EnrichSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    database_url: str = Field(default="postgresql://ship:ship_dev_password@127.0.0.1:5433/ship",
                              validation_alias=AliasChoices("DATABASE_URL", "SHIP_DATABASE_URL"))
    photo_cache_dir: str = Field(default="data/photo_cache",
                                 validation_alias=AliasChoices("PHOTO_CACHE_DIR", "SHIP_PHOTO_CACHE_DIR"))
    # Wikimedia rejects (403) User-Agents without a contact URL/address.
    user_agent: str = Field(default="AquaTrace/0.1 (https://github.com/hari079/AquaTrace; vessel photo enrichment)",
                            validation_alias=AliasChoices("PHOTO_USER_AGENT", "SHIP_PHOTO_USER_AGENT"))
    name_lookup: bool = Field(default=False, validation_alias=AliasChoices("PHOTO_NAME_LOOKUP"))
    request_interval_s: float = 1.0
    idle_sleep_s: float = 60.0
    batch: int = 20
    max_consecutive_errors: int = 5
    breaker_sleep_s: float = 600.0
    log_level: str = Field(default="INFO", validation_alias=AliasChoices("LOG_LEVEL", "SHIP_LOG_LEVEL"))


async def cache_thumbnail(client: httpx.AsyncClient, cand: PhotoCandidate, mmsi: int,
                          cache_dir: Path, max_bytes: int = 2_000_000) -> str | None:
    if not cand.thumbnail_url:
        return None
    try:
        resp = await client.get(cand.thumbnail_url)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        logger.warning("thumbnail download failed mmsi=%s: %s", mmsi, exc)
        return None
    if len(resp.content) > max_bytes or not resp.headers.get("content-type", "").startswith("image/"):
        return None
    ext = {"image/png": ".png", "image/webp": ".webp", "image/svg+xml": ".svg"}.get(
        resp.headers["content-type"].split(";")[0], ".jpg")
    digest = hashlib.sha256(cand.thumbnail_url.encode()).hexdigest()[:10]
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"{mmsi}_{digest}{ext}"
    path.write_bytes(resp.content)
    return str(path)


async def enrich_one(conn: psycopg.AsyncConnection[Any], client: httpx.AsyncClient,
                     provider: WikimediaProvider, vessel: VesselRef, cache_dir: Path) -> str:
    try:
        cand = await provider.lookup(vessel)
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        await conn.execute(RECORD, (vessel.mmsi, provider.name, vessel.imo, "error", str(exc)[:300]))
        raise
    if provider.last_public_info:
        await conn.execute("UPDATE vessels SET public_info = %s WHERE mmsi = %s",
                           (json.dumps(provider.last_public_info), vessel.mmsi))
    if cand is None:
        await conn.execute(RECORD, (vessel.mmsi, provider.name, vessel.imo, "not_found", None))
        return "not_found"
    cache_path = await cache_thumbnail(client, cand, vessel.mmsi, cache_dir)
    async with conn.cursor() as cur:
        await cur.execute(SAVE_PHOTO, (vessel.mmsi, vessel.imo, cand.url, cand.thumbnail_url, cand.source,
                                       cand.license, cand.attribution, cand.verified,
                                       cand.provider_ref, cache_path))
        row = await cur.fetchone()
    assert row is not None
    await conn.execute("UPDATE vessels SET photo_id = %s WHERE mmsi = %s", (row[0], vessel.mmsi))
    await conn.execute(RECORD, (vessel.mmsi, provider.name, vessel.imo, "found", cand.provider_ref))
    return "found"


async def run(settings: EnrichSettings, once: bool = False) -> dict[str, int]:
    counts = {"found": 0, "not_found": 0, "error": 0}
    errors_in_row = 0
    headers = {"User-Agent": settings.user_agent}
    async with httpx.AsyncClient(headers=headers, timeout=20, follow_redirects=True) as client, \
            await psycopg.AsyncConnection.connect(settings.database_url, autocommit=True) as conn:
        provider = WikimediaProvider(client, name_lookup=settings.name_lookup)
        while True:
            async with conn.cursor() as cur:
                await cur.execute(PENDING, {"name_lookup": settings.name_lookup,
                                            "provider": provider.name, "limit": settings.batch})
                pending = [VesselRef(*r) for r in await cur.fetchall()]
            for vessel in pending:
                try:
                    counts[await enrich_one(conn, client, provider, vessel, Path(settings.photo_cache_dir))] += 1
                    errors_in_row = 0
                except (httpx.HTTPError, ValueError, KeyError) as exc:
                    counts["error"] += 1
                    errors_in_row += 1
                    logger.warning("lookup failed mmsi=%s: %s", vessel.mmsi, exc)
                    if errors_in_row >= settings.max_consecutive_errors:
                        logger.error("circuit open: %d consecutive errors; pausing %.0fs",
                                     errors_in_row, settings.breaker_sleep_s)
                        if once:
                            return counts
                        await asyncio.sleep(settings.breaker_sleep_s)
                        errors_in_row = 0
                await asyncio.sleep(settings.request_interval_s)
            logger.info("enrichment pass: %s", counts)
            if once:
                return counts
            if not pending:
                await asyncio.sleep(settings.idle_sleep_s)


def main(argv: list[str] | None = None) -> None:
    import argparse

    parser = argparse.ArgumentParser(description="Vessel photo / public-info enrichment worker")
    parser.add_argument("--once", action="store_true", help="process one batch and exit")
    args = parser.parse_args(argv)
    settings = EnrichSettings()
    configure_logging(settings.log_level, "json")
    import logging

    logging.getLogger("httpx").setLevel(logging.WARNING)  # request URLs are long and noisy
    coro = run(settings, once=args.once)
    if sys.platform == "win32":
        asyncio.run(coro, loop_factory=lambda: asyncio.SelectorEventLoop())
    else:
        asyncio.run(coro)
