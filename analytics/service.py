"""DB-aware analytics shared by the API (on demand) and the worker (scheduled)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from analytics.cleaning import clean_trajectory
from analytics.places import PlaceIndex
from analytics.segmentation import classify_stop, segment_voyages
from analytics.trajectory import Fix, analyze, gap_threshold_s

WINDOWS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}

FIXES_SQL = """
SELECT event_time, lat, lon, sog_knots, cog_degrees, heading_degrees, nav_status, suspect_jump
FROM vessel_positions
WHERE mmsi = %(m)s AND event_time >= %(s)s AND event_time < %(e)s
ORDER BY event_time
"""

FIXES_BUCKET_SQL = """
SELECT DISTINCT ON (time_bucket(make_interval(secs => %(b)s), event_time))
       event_time, lat, lon, sog_knots, cog_degrees, heading_degrees, nav_status, suspect_jump
FROM vessel_positions
WHERE mmsi = %(m)s AND event_time >= %(s)s AND event_time < %(e)s
ORDER BY time_bucket(make_interval(secs => %(b)s), event_time), event_time
"""


def r1(x: float | None) -> float | None:
    """Positions are stored as float4; round away float32 noise."""
    return None if x is None else round(float(x), 1)


def row_to_fix(r: dict[str, Any]) -> Fix:
    return Fix(t=r["event_time"], lat=r["lat"], lon=r["lon"], sog=r1(r["sog_knots"]), cog=r1(r["cog_degrees"]),
               heading=r["heading_degrees"], nav_status=r["nav_status"], suspect_jump=r["suspect_jump"])


def bucket_for(window_s: float) -> int | None:
    """Thin long windows so analytics stay bounded (<= ~45k fixes)."""
    if window_s <= 86_400:
        return None
    return 60 if window_s <= 30 * 86_400 else 300


async def _rows(conn: psycopg.AsyncConnection[Any], sql: str, params: Any) -> list[dict[str, Any]]:
    cur = await conn.execute(sql, params)
    cols = [d.name for d in cur.description or []]
    return [r if isinstance(r, dict) else dict(zip(cols, r, strict=True)) for r in await cur.fetchall()]


async def fetch_fixes(conn: psycopg.AsyncConnection[Any], mmsi: int, start: datetime, end: datetime,
                      bucket_s: int | None = None) -> list[Fix]:
    sql = FIXES_BUCKET_SQL if bucket_s else FIXES_SQL
    return [row_to_fix(r) for r in await _rows(conn, sql, {"m": mmsi, "s": start, "e": end, "b": bucket_s})]


async def destination_changes(conn: psycopg.AsyncConnection[Any], mmsi: int, start: datetime,
                              end: datetime) -> list[dict[str, Any]]:
    rows = await _rows(conn, """
        SELECT observed_at, destination FROM vessel_static_history
        WHERE mmsi = %s AND msg_type = 'ShipStaticData' AND observed_at < %s ORDER BY observed_at""", (mmsi, end))
    changes, prev = [], None
    for i, r in enumerate(rows):
        if i > 0 and r["destination"] != prev and r["observed_at"] >= start:
            changes.append({"observed_at": r["observed_at"], "from_destination": prev,
                            "to_destination": r["destination"]})
        prev = r["destination"]
    return changes


async def compute_vessel_analytics(conn: psycopg.AsyncConnection[Any], mmsi: int, window: str,
                                   places: PlaceIndex, end: datetime | None = None,
                                   fixes: list[Fix] | None = None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (VesselAnalytics payload, voyages)."""
    end = end or datetime.now(UTC)
    span = WINDOWS[window]
    start = end - timedelta(seconds=span)
    bucket = bucket_for(span)
    raw = fixes if fixes is not None else await fetch_fixes(conn, mmsi, start, end, bucket)
    cleaned, cleaning = clean_trajectory(raw)
    result = analyze(cleaned, start, end)

    port_calls, anchorage = [], []
    for s in result["stops"]:
        port = places.port(s["lat"], s["lon"])
        anch = places.anchorage(s["lat"], s["lon"])
        s["kind"], s["basis"] = classify_stop(s, port, anch)
        s["port"] = port
        if port:
            port_calls.append({"port": port, "arrival": s["start"], "departure": s["end"],
                               "dwell_min": s["duration_min"], "kind": s["kind"],
                               "method": "stop (SOG<0.5 kn >= 15 min) inside port polygon; " + s["basis"]})
        elif s["kind"] == "at_anchor":
            anchorage.append(s)
    voyages = segment_voyages(cleaned, result["stops"], gap_threshold_s(cleaned), start, end)
    spikes = cleaning["spikes_removed"]
    payload = {
        **result, "mmsi": mmsi, "window": window, "window_start": start, "window_end": end,
        "computed_at": datetime.now(UTC), "resampled": f"first fix per {bucket} s" if bucket else None,
        "port_calls": port_calls, "anchorage_dwell": anchorage,
        "destination_changes": await destination_changes(conn, mmsi, start, end),
        "cleaning": {**cleaning, "spikes_removed": len(spikes), "spike_examples": spikes[:5]},
        "voyages": [{**v, "origin_port": v["origin_port"], "destination_port": v["destination_port"]}
                    for v in voyages],
    }
    return payload, voyages


async def store_snapshot(conn: psycopg.AsyncConnection[Any], mmsi: int, window: str, payload_json: dict[str, Any],
                         method: str) -> None:
    await conn.execute("""
        INSERT INTO analytics_snapshots (mmsi, "window", computed_at, metrics, method)
        VALUES (%s, %s, now(), %s, %s)
        ON CONFLICT (mmsi, "window") DO UPDATE SET computed_at = now(), metrics = EXCLUDED.metrics,
            method = EXCLUDED.method""", (mmsi, window, json.dumps(payload_json), method))


async def store_voyages_and_calls(conn: psycopg.AsyncConnection[Any], mmsi: int, payload: dict[str, Any],
                                  voyages: list[dict[str, Any]]) -> tuple[int, int]:
    calls = 0
    for c in payload["port_calls"]:
        cur = await conn.execute("""
            INSERT INTO port_calls (mmsi, port_id, arrival, departure, dwell_minutes, method, source, kind, evidence)
            VALUES (%s, %s, %s, %s, %s, %s, 'derived', %s, %s)
            ON CONFLICT (mmsi, port_id, arrival) DO UPDATE SET departure = EXCLUDED.departure,
                dwell_minutes = EXCLUDED.dwell_minutes, kind = EXCLUDED.kind""",
            (mmsi, c["port"]["id"], c["arrival"], c["departure"], c["dwell_min"], c["method"], c["kind"],
             json.dumps({"stop_start": c["arrival"], "stop_end": c["departure"]}, default=str)))
        calls += cur.rowcount
    n = 0
    for v in voyages:
        if not v["complete"] and v["ended_by"] == "window_end":
            continue  # still under way: stored once it ends
        cur = await conn.execute("""
            INSERT INTO voyages (mmsi, start_time, end_time, origin_port_id, destination_port_id, distance_nm,
                duration_min, avg_sog_knots, max_sog_knots, fixes, started_by, ended_by, complete, method)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (mmsi, start_time) DO UPDATE SET end_time = EXCLUDED.end_time,
                destination_port_id = EXCLUDED.destination_port_id, distance_nm = EXCLUDED.distance_nm,
                duration_min = EXCLUDED.duration_min, ended_by = EXCLUDED.ended_by, complete = EXCLUDED.complete,
                computed_at = now()""",
            (mmsi, v["start_time"], v["end_time"], (v["origin_port"] or {}).get("id"),
             (v["destination_port"] or {}).get("id"), v["distance_nm"], v["duration_min"], v["avg_sog_knots"],
             v["max_sog_knots"], v["fixes"], v["started_by"], v["ended_by"], v["complete"], v["method"]))
        n += cur.rowcount
    return calls, n
