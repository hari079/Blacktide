"""Independent validator: re-checks every claim against the database before a report is released.

It does not reuse the specialists' queries or values. For each claim's ``verify`` spec it
runs its own SQL, and for derived metrics it re-fetches the raw positions and recomputes
the metric with the pure analytics functions. Outcomes per claim: ``verified``, ``mismatch``
(blocks release) or ``unsupported`` (no executable spec, also blocks release).
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import psycopg

from analytics.cleaning import clean_trajectory
from analytics.geo import haversine_nm
from analytics.trajectory import Fix, analyze
from investigation.claims import Claim

Conn = psycopg.AsyncConnection[dict[str, Any]]
SPANS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s)


async def _one(conn: Conn, sql: str, params: Any) -> dict[str, Any] | None:
    cur = await conn.execute(sql, params)
    return await cur.fetchone()


async def _raw_fixes(conn: Conn, mmsi: int, start: datetime, end: datetime, window: str | None) -> list[Fix]:
    span = SPANS.get(window or "", 0)
    if span > 86400:  # long windows are analysed at one fix per minute (same rule as the analytics layer)
        sql = """SELECT DISTINCT ON (time_bucket('60 seconds', event_time))
                        event_time, lat, lon, sog_knots, cog_degrees, heading_degrees, nav_status, suspect_jump
                 FROM vessel_positions WHERE mmsi = %s AND event_time >= %s AND event_time < %s
                 ORDER BY time_bucket('60 seconds', event_time), event_time"""
    else:
        sql = """SELECT event_time, lat, lon, sog_knots, cog_degrees, heading_degrees, nav_status, suspect_jump
                 FROM vessel_positions WHERE mmsi = %s AND event_time >= %s AND event_time < %s ORDER BY event_time"""
    cur = await conn.execute(sql, (mmsi, start, end))
    out = []
    for r in await cur.fetchall():
        sog = None if r["sog_knots"] is None else round(float(r["sog_knots"]), 1)
        cog = None if r["cog_degrees"] is None else round(float(r["cog_degrees"]), 1)
        out.append(Fix(t=r["event_time"], lat=r["lat"], lon=r["lon"], sog=sog, cog=cog, heading=r["heading_degrees"],
                       nav_status=r["nav_status"], suspect_jump=r["suspect_jump"]))
    return out


def _close(a: Any, b: Any, tol: float = 1e-6) -> bool:
    if a is None or b is None:
        return a is b
    return math.isclose(float(a), float(b), rel_tol=tol, abs_tol=1e-6)


async def verify_claim(conn: Conn, c: Claim, cache: dict[Any, Any]) -> dict[str, Any]:
    spec = c.verify
    t = spec.get("type")
    found: Any = None
    ok = False
    if t == "identity":
        r = await _one(conn, f"SELECT {spec['field']} AS v FROM vessels WHERE mmsi = %s",  # noqa: S608
                       (spec["mmsi"],)) if spec["field"] in {"name", "imo", "call_sign", "vessel_class",
                                                              "flag_country"} else None
        found = r["v"] if r else None
        ok = found == spec["value"]
    elif t == "position_count":
        extra = " AND suspect_jump" if spec.get("suspect_jump") else ""
        r = await _one(conn, "SELECT count(*) AS n FROM vessel_positions WHERE mmsi = %s AND event_time >= %s "
                             f"AND event_time < %s{extra}", (spec["mmsi"], _t(spec["start"]), _t(spec["end"])))
        found = r["n"] if r else None
        ok = found == spec["expected"]
    elif t == "fix_at":
        r = await _one(conn, """SELECT lat, lon FROM vessel_positions WHERE mmsi = %s
                                AND event_time BETWEEN %s AND %s ORDER BY event_time LIMIT 1""",
                       (spec["mmsi"], _t(spec["t"]) - timedelta(seconds=1), _t(spec["t"]) + timedelta(seconds=1)))
        if r:
            d_m = haversine_nm(r["lat"], r["lon"], spec["lat"], spec["lon"]) * 1852
            found, ok = {"lat": r["lat"], "lon": r["lon"], "distance_m": round(d_m, 1)}, d_m <= 50
    elif t == "outages":
        r = await _one(conn, """
            WITH mm AS (SELECT time_bucket('1 minute', received_at) AS b FROM vessel_positions
                        WHERE received_at >= %s - interval '1 hour' AND received_at < %s GROUP BY 1),
                 g AS (SELECT b, lead(b) OVER (ORDER BY b) AS nb FROM mm)
            SELECT count(*) AS n FROM g WHERE nb - b > interval '5 minutes' AND nb > %s AND b < %s""",
            (_t(spec["start"]), _t(spec["end"]), _t(spec["start"]), _t(spec["end"])))
        found = r["n"] if r else None
        ok = found == spec["expected"]
    elif t == "anomaly":
        r = await _one(conn, "SELECT mmsi, type, severity FROM anomalies WHERE id = %s", (spec["id"],))
        found = dict(r) if r else None
        ok = r is not None and r["mmsi"] == spec["mmsi"] and r["type"] == spec["anomaly_type"] and \
            r["severity"] == spec["severity"]
    elif t == "anomaly_count":
        types = spec.get("anomaly_types") or [spec["anomaly_type"]]
        r = await _one(conn, """SELECT count(*) AS n FROM anomalies WHERE mmsi = %s AND type = ANY(%s)
                                AND window_end >= %s AND window_start < %s""",
                       (spec["mmsi"], types, _t(spec["start"]), _t(spec["end"])))
        found = r["n"] if r else None
        ok = found == spec["expected"]
    elif t == "risk":
        r = await _one(conn, """SELECT risk_score, level FROM risk_history WHERE mmsi = %s AND computed_at = %s""",
                       (spec["mmsi"], _t(spec["computed_at"])))
        if r is None:
            r = await _one(conn, "SELECT risk_score, level FROM risk_scores WHERE mmsi = %s AND computed_at = %s",
                           (spec["mmsi"], _t(spec["computed_at"])))
        found = None if r is None else {"score": round(float(r["risk_score"]), 4), "level": r["level"]}
        ok = found is not None and _close(found["score"], spec["score"], 1e-4) and found["level"] == spec["level"]
    elif t == "risk_absent":
        r = await _one(conn, "SELECT 1 AS x FROM risk_scores WHERE mmsi = %s", (spec["mmsi"],))
        found, ok = r is not None, r is None
    elif t == "port_call":
        r = await _one(conn, "SELECT mmsi, port_id, arrival FROM port_calls WHERE id = %s", (spec["id"],))
        found = None if r is None else {"mmsi": r["mmsi"], "port_id": r["port_id"], "arrival": r["arrival"].isoformat()}
        ok = r is not None and r["mmsi"] == spec["mmsi"] and r["port_id"] == spec["port_id"] and \
            r["arrival"] == _t(spec["arrival"])
    elif t == "static_report":
        r = await _one(conn, """SELECT destination FROM vessel_static_history WHERE mmsi = %s AND observed_at = %s
                                AND msg_type = 'ShipStaticData'""", (spec["mmsi"], _t(spec["observed_at"])))
        found = r["destination"] if r else None
        ok = found == spec["value"]
    elif t == "recompute":
        key = (spec["mmsi"], spec["start"], spec["end"], spec.get("window"))
        if key not in cache:
            fixes = await _raw_fixes(conn, spec["mmsi"], _t(spec["start"]), _t(spec["end"]), spec.get("window"))
            cleaned, _ = clean_trajectory(fixes)
            cache[key] = (fixes, analyze(cleaned, _t(spec["start"]), _t(spec["end"])) if cleaned else None)
        fixes, res = cache[key]
        res = res or {}
        metric = spec["metric"]
        if metric == "median_interval_s":
            iv = [(b.t - a.t).total_seconds() for a, b in zip(fixes, fixes[1:], strict=False)]
            found = round(statistics.median(iv), 1) if iv else None
        elif res:
            val = res.get(metric)
            found = len(val) if isinstance(val, list) else val
        ok = _close(found, spec["value"])
    elif t == "lane_recompute":
        from models import registry
        from models.lanes import LaneModel

        try:
            lm = LaneModel.load(registry.model_dir(spec["model"], spec["version"]))
            dev = float(lm.deviation_km(np.array([spec["lat"]]), np.array([spec["lon"]]), np.array([spec["cog"]]))[0])
            fx = await _one(conn, """SELECT 1 AS x FROM vessel_positions WHERE mmsi = %s AND event_time = %s
                                     AND lat = %s AND lon = %s""", (spec["mmsi"], _t(spec["t"]), spec["lat"], spec["lon"]))
            found = {"deviation_km": round(dev, 3), "input_fix_found": fx is not None}
            ok = fx is not None and _close(round(dev, 3), spec["deviation_km"], 1e-3)
        except (OSError, KeyError) as exc:
            found = f"model unavailable: {exc}"
    else:
        return {"claim": c.id, "status": "unsupported", "reason": f"no executable verification for type {t!r}"}
    return {"claim": c.id, "status": "verified" if ok else "mismatch", "check": t, "expected": c.value,
            "found": found}


async def validate(conn: Conn, claims: list[Claim]) -> dict[str, Any]:
    cache: dict[Any, Any] = {}
    results = [await verify_claim(conn, c, cache) for c in claims]
    counts: dict[str, int] = {}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    blocked = [r for r in results if r["status"] != "verified"]
    return {"status": "validated" if not blocked else "blocked", "counts": counts, "results": results,
            "blocking": blocked, "method": "independent re-query of every claim (own SQL; derived metrics "
                                           "recomputed from raw positions; model outputs re-scored)"}
