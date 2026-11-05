"""Shared SQL helpers for v1 routes."""

from __future__ import annotations

import time
from typing import Any

from psycopg import AsyncConnection

from analytics.places import PlaceIndex
from analytics.service import r1
from ingest.shiptypes import decode_nav_status
from services.api.v1.db import fetch_all

DBConn = AsyncConnection[dict[str, Any]]

SUMMARY_SELECT = """
SELECT vl.mmsi, v.name, v.imo, v.call_sign, v.vessel_class, v.ship_type_code, v.flag_iso2,
       vl.lat, vl.lon, vl.sog_knots, vl.cog_degrees, vl.heading_degrees, vl.nav_status,
       vl.event_time, vl.received_at, vl.region, vl.suspect_jump, vl.source,
       EXISTS (SELECT 1 FROM anomalies a WHERE a.mmsi = vl.mmsi AND a.status = 'open') AS has_open_anomaly
FROM vessel_latest vl LEFT JOIN vessels v USING (mmsi)
"""


KINEMATIC = ("sog_knots", "cog_degrees", "rot_deg_min", "implied_speed_knots")


def tidy(r: dict[str, Any]) -> dict[str, Any]:
    out = dict(r)
    for k in KINEMATIC:
        if k in out:
            out[k] = r1(out[k])
    return out


def summary_row(r: dict[str, Any]) -> dict[str, Any]:
    out = tidy(r)
    out["nav_status_label"] = decode_nav_status(r.get("nav_status"))
    return out


_places: tuple[float, PlaceIndex] | None = None


async def place_index(conn: DBConn, ttl_s: float = 300.0) -> PlaceIndex:
    """Ports + anchorage zones as an in-memory STRtree, refreshed every 5 minutes."""
    global _places
    now = time.monotonic()
    if _places is None or now - _places[0] > ttl_s:
        _places = (now, await PlaceIndex.load(conn))
    return _places[1]


async def ports_containing(conn: DBConn, points: list[tuple[float, float]]) -> list[dict[str, Any] | None]:
    """For each (lat, lon), the smallest port polygon covering it (or None)."""
    if not points:
        return []
    rows = await fetch_all(conn, """
        SELECT i, p.id, p.name, p.country
        FROM unnest(%s::float8[], %s::float8[]) WITH ORDINALITY AS q(lat, lon, i)
        LEFT JOIN LATERAL (
            SELECT id, name, country FROM ports
            WHERE ST_Covers(geom, ST_SetSRID(ST_MakePoint(q.lon, q.lat), 4326)::geography)
            ORDER BY ST_Area(geom) LIMIT 1
        ) p ON true
        ORDER BY i
    """, ([p[0] for p in points], [p[1] for p in points]))
    return [{"id": r["id"], "name": r["name"], "country": r["country"]} if r["id"] else None for r in rows]
