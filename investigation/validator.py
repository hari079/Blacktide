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
        if ok and "name" in spec:
            ok, found = await _name_ok(conn, spec, found)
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
        if ok and "name" in spec:
            ok, found = await _name_ok(conn, spec, found)
    elif t == "risk_absent":
        r = await _one(conn, "SELECT 1 AS x FROM risk_scores WHERE mmsi = %s", (spec["mmsi"],))
        found, ok = r is not None, r is None
    elif t == "port_call":
        r = await _one(conn, "SELECT mmsi, port_id, arrival FROM port_calls WHERE id = %s", (spec["id"],))
        found = None if r is None else {"mmsi": r["mmsi"], "port_id": r["port_id"], "arrival": r["arrival"].isoformat()}
        ok = r is not None and r["mmsi"] == spec["mmsi"] and r["port_id"] == spec["port_id"] and \
            r["arrival"] == _t(spec["arrival"])
        if ok and "port_name" in spec:
            p = await _one(conn, "SELECT name FROM ports WHERE id = %s", (spec["port_id"],))
            ok = p is not None and p["name"] == spec["port_name"]
        if ok and "name" in spec:
            ok, found = await _name_ok(conn, spec, found)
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
    elif t == "speed_fix":
        r = await _one(conn, """SELECT sog_knots FROM vessel_positions WHERE mmsi = %s AND event_time = %s
                                AND sog_knots IS NOT NULL AND NOT suspect_jump""", (spec["mmsi"], _t(spec["t"])))
        found = None if r is None else float(r["sog_knots"])
        ok = found is not None and _close(found, spec["knots"])
        if ok and "name" in spec:
            ok, found = await _name_ok(conn, spec, found)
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
    elif t == "nearby_vessels":
        # Own SQL (geometry distance on the stored points), not the specialist's query.
        cur = await conn.execute("""
            SELECT array_agg(o ORDER BY o) AS m FROM (
                SELECT DISTINCT mmsi AS o FROM vessel_positions
                WHERE mmsi <> %s AND event_time >= %s AND event_time < %s
                  AND ST_Distance(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography) <= %s
                ORDER BY o LIMIT 50) x""",
            (spec["mmsi"], _t(spec["start"]), _t(spec["end"]), spec["lon"], spec["lat"], spec["radius_nm"] * 1852))
        r = await cur.fetchone()
        others = list((r or {}).get("m") or [])[:50]
        found = {"count": len(others), "others": others}
        ok = len(others) == spec["expected"] and others == list(spec.get("others") or [])
    elif t in FLEET_CHECKS:
        found = await FLEET_CHECKS[t](conn, spec)
        from investigation.fleet import (
            live_tolerance,  # derived from the claim's filters, never read from it
        )

        tol = live_tolerance(spec)
        ok = isinstance(found, int) and abs(found - spec["expected"]) <= tol
        if ok and found != spec["expected"]:  # within the live-data tolerance: say so
            found = {"count": found, "drift": found - spec["expected"], "tolerance": tol}
    else:
        return {"claim": c.id, "status": "unsupported", "reason": f"no executable verification for type {t!r}"}
    return {"claim": c.id, "status": "verified" if ok else "mismatch", "check": t, "expected": c.value,
            "found": found}


# -- fleet-wide counts ---------------------------------------------------------------------------
# Written independently of investigation.fleet: same definitions, own SQL. Every count is frozen at
# the claim's end (rows received / detected / computed later are excluded), so it is reproducible.
async def _name_ok(conn: Conn, spec: dict[str, Any], found: Any) -> tuple[bool, Any]:
    r = await _one(conn, "SELECT name FROM vessels WHERE mmsi = %s", (spec["mmsi"],))
    name = r["name"] if r else None
    return name == spec["name"], {"record": found, "vessel_name": name}


def _envelopes(regions: list[str], col: str) -> tuple[str, list[Any]]:
    from investigation.fleet import (
        region_table,  # region boxes come from config, not from the claim
    )

    clauses, params = [], []
    for rid in regions:
        for (lat0, lon0), (lat1, lon1) in region_table().get(rid, {}).get("boxes", []):
            clauses.append(f"ST_Intersects({col}, ST_MakeEnvelope(%s, %s, %s, %s, 4326))")
            params += [lon0, lat0, lon1, lat1]
    return ("(" + " OR ".join(clauses) + ")" if clauses else "FALSE"), params


async def _near(conn: Conn, spec: dict[str, Any], col: str) -> tuple[str, list[Any]] | None:
    """The circle around a named place. Coordinates come from the places / ports table by id, never
    from the claim; a missing place or an unreasonable radius makes the check fail (None)."""
    n = spec.get("near")
    if not n:
        return "TRUE", []
    radius = float(n.get("radius_m") or 0)
    if not 0 < radius <= 500_000:
        return None
    if n.get("source") == "place":
        r = await _one(conn, "SELECT lat, lon FROM places WHERE id = %s", (int(n["id"]),))
    elif n.get("source") == "port":
        r = await _one(conn, "SELECT ST_Y(center::geometry) AS lat, ST_X(center::geometry) AS lon FROM ports "
                             "WHERE id = %s", (int(n["id"]),))
    else:
        return None
    if not r:
        return None
    return (f"ST_DWithin(({col})::geography, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)",
            [r["lon"], r["lat"], radius])


async def _fleet_vessels(conn: Conn, spec: dict[str, Any]) -> int:
    end = _t(spec["end"])
    sql = ["SELECT count(DISTINCT p.mmsi) AS n FROM vessel_positions p",
           "WHERE p.event_time >= %s AND p.event_time < %s AND p.received_at < %s"]
    params: list[Any] = [_t(spec["start"]), end, end]
    if spec.get("regions"):
        sql.append("AND p.region = ANY(%s)")
        params.append(spec["regions"])
    if spec.get("classes"):
        sql.append("AND p.mmsi IN (SELECT mmsi FROM vessels WHERE vessel_class = ANY(%s))")
        params.append(spec["classes"])
    near = await _near(conn, spec, "p.geom")
    if near is None:
        return -1
    sql.append("AND " + near[0])
    params += near[1]
    r = await _one(conn, " ".join(sql), params)
    return int(r["n"]) if r else -1


async def _fleet_anomalies(conn: Conn, spec: dict[str, Any]) -> int:
    end = _t(spec["end"])
    what = "count(DISTINCT x.mmsi)" if spec.get("distinct_vessels") else "count(*)"
    sql = [f"SELECT {what} AS n FROM anomalies x",
           "WHERE x.window_end >= %s AND x.window_start < %s AND x.detected_at < %s"]
    params: list[Any] = [_t(spec["start"]), end, end]
    if spec.get("anomaly_types"):
        sql.append("AND x.type = ANY(%s)")
        params.append(spec["anomaly_types"])
    if spec.get("classes"):
        sql.append("AND x.mmsi IN (SELECT mmsi FROM vessels WHERE vessel_class = ANY(%s))")
        params.append(spec["classes"])
    if spec.get("regions"):
        box, bp = _envelopes(spec["regions"], "x.geom")
        sql.append(f"AND ((x.geom IS NOT NULL AND {box}) OR (x.geom IS NULL AND x.mmsi IN "
                   "(SELECT mmsi FROM vessel_latest WHERE region = ANY(%s))))")
        params += [*bp, spec["regions"]]
    near = await _near(conn, spec, "COALESCE(x.geom, (SELECT geom FROM vessel_latest WHERE mmsi = x.mmsi)::geography)")
    if near is None:
        return -1
    sql.append("AND " + near[0])
    params += near[1]
    r = await _one(conn, " ".join(sql), params)
    return int(r["n"]) if r else -1


async def _fleet_risk(conn: Conn, spec: dict[str, Any]) -> int:
    from investigation.fleet import RISK_LOOKBACK

    end = _t(spec["end"])
    sql = [f"""SELECT count(*) AS n FROM (
                SELECT DISTINCT ON (mmsi) mmsi, level FROM risk_history
                WHERE computed_at <= %s AND computed_at > %s - interval '{RISK_LOOKBACK}'
                ORDER BY mmsi, computed_at DESC) r WHERE TRUE"""]
    params: list[Any] = [end, end]
    if spec.get("level"):
        sql.append("AND r.level = %s")
        params.append(spec["level"])
    if spec.get("regions"):
        sql.append("AND r.mmsi IN (SELECT mmsi FROM vessel_latest WHERE region = ANY(%s))")
        params.append(spec["regions"])
    if spec.get("classes"):
        sql.append("AND r.mmsi IN (SELECT mmsi FROM vessels WHERE vessel_class = ANY(%s))")
        params.append(spec["classes"])
    near = await _near(conn, spec, "(SELECT geom FROM vessel_latest WHERE mmsi = r.mmsi)")
    if near is None:
        return -1
    sql.append("AND " + near[0])
    params += near[1]
    r = await _one(conn, " ".join(sql), params)
    return int(r["n"]) if r else -1


async def _fleet_speed(conn: Conn, spec: dict[str, Any]) -> int:
    """'vessels': ships with a usable speed report; 'above'/'below': reports beyond the claimed extreme."""
    end = _t(spec["end"])
    what = "count(DISTINCT p.mmsi)" if spec["mode"] == "vessels" else "count(*)"
    sql = [f"SELECT {what} AS n FROM vessel_positions p",
           "WHERE p.event_time >= %s AND p.event_time < %s AND p.received_at < %s AND p.sog_knots IS NOT NULL",
           "AND NOT p.suspect_jump AND p.sog_knots <= %s AND p.sog_knots >= %s"]
    params: list[Any] = [_t(spec["start"]), end, end, spec["max_knots"], spec["min_knots"]]
    if spec["mode"] in ("above", "below"):
        # Compare as real, the column type: Python reads 40.7 as a double that a widened real exceeds.
        sql.append("AND p.sog_knots > %s::real" if spec["mode"] == "above" else "AND p.sog_knots < %s::real")
        params.append(spec["threshold"])
    if spec.get("regions"):
        sql.append("AND p.region = ANY(%s)")
        params.append(spec["regions"])
    if spec.get("classes"):
        sql.append("AND p.mmsi IN (SELECT mmsi FROM vessels WHERE vessel_class = ANY(%s))")
        params.append(spec["classes"])
    near = await _near(conn, spec, "p.geom")
    if near is None:
        return -1
    sql.append("AND " + near[0])
    params += near[1]
    r = await _one(conn, " ".join(sql), params)
    return int(r["n"]) if r else -1


async def _fleet_port_calls(conn: Conn, spec: dict[str, Any]) -> int | dict[str, Any]:
    sql = ["SELECT count(*) AS n FROM port_calls c JOIN ports p ON p.id = c.port_id",
           "WHERE c.arrival >= %s AND c.arrival < %s"]
    params: list[Any] = [_t(spec["start"]), _t(spec["end"])]
    if spec.get("port_ids"):
        sql.append("AND c.port_id = ANY(%s)")
        params.append(spec["port_ids"])
    if spec.get("classes"):
        sql.append("AND c.mmsi IN (SELECT mmsi FROM vessels WHERE vessel_class = ANY(%s))")
        params.append(spec["classes"])
    if spec.get("regions"):
        box, bp = _envelopes(spec["regions"], "p.center")
        sql.append(f"AND {box}")
        params += bp
    near = await _near(conn, spec, "p.center")
    if near is None:
        return -1
    sql.append("AND " + near[0])
    params += near[1]
    r = await _one(conn, " ".join(sql), params)
    n = int(r["n"]) if r else -1
    if spec.get("port_name"):  # the port named in the sentence must be the counted port
        p = await _one(conn, "SELECT name FROM ports WHERE id = %s", (spec["port_ids"][0],))
        if not p or p["name"] != spec["port_name"]:
            return {"count": n, "port_name": p["name"] if p else None}
    return n


FLEET_CHECKS = {"fleet_vessel_count": _fleet_vessels, "fleet_anomaly_count": _fleet_anomalies,
                "fleet_risk_count": _fleet_risk, "fleet_port_call_count": _fleet_port_calls,
                "fleet_speed": _fleet_speed}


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
