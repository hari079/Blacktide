"""Map data for an investigation report: where the evidence happened.

Everything here is read back from the database for the report's own window and ships, so the map shows
the same facts the validator checked: the investigated ships' tracks, the findings with their locations
(position jumps, collision partners and closest approach, meetings at sea, loitering), the ships the
route agent found near a stop, port calls, and for fleet questions the area searched.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import psycopg

from analytics.service import bucket_for, fetch_fixes
from analytics.trajectory import Fix, douglas_peucker, downsample
from investigation import fleet

Conn = psycopg.AsyncConnection[Any]
MAX_SUBJECTS = 5
MAX_PARTNERS = 8
MAX_EVENTS = 200
SEVERITY_RANK = {"critical": 4, "high": 3, "medium": 2, "low": 1}


def _dt(v: Any) -> datetime:
    return v if isinstance(v, datetime) else datetime.fromisoformat(str(v))


def _pt(d: Any) -> list[float] | None:
    """[lon, lat] from an evidence fix such as {"lat": .., "lon": ..}."""
    if isinstance(d, dict) and d.get("lat") is not None and d.get("lon") is not None:
        return [round(float(d["lon"]), 6), round(float(d["lat"]), 6)]
    return None


def track(fixes: list[Fix], max_points: int = 700) -> dict[str, Any] | None:
    """A simplified track with a time and speed for each kept point (for playback)."""
    if len(fixes) < 2:
        return None
    idx = downsample(douglas_peucker(fixes, 25.0), max_points)
    pts = [fixes[i] for i in idx]
    return {"coordinates": [[round(p.lon, 6), round(p.lat, 6)] for p in pts],
            "times": [p.t.isoformat() for p in pts], "sog": [p.sog for p in pts]}


def _event(row: dict[str, Any], claim_of: dict[int, str]) -> dict[str, Any] | None:
    ev = row["evidence"] or {}
    line = None
    extra: dict[str, Any] = {}
    t = row["type"]
    if t == "position_jump":
        a, b = _pt(ev.get("from")), _pt(ev.get("to"))
        line = [a, b] if a and b else None
        extra = {"distance_nm": ev.get("distance_nm"), "implied_knots": ev.get("implied_speed_knots")}
    elif t == "collision_risk":
        a, b = _pt(ev.get("this_fix")), _pt(ev.get("other_fix"))
        line = [a, b] if a and b else None
        cpa = ev.get("cpa") or {}
        extra = {"cpa_nm": cpa.get("cpa_nm"), "tcpa_min": cpa.get("tcpa_min"),
                 "distance_nm": cpa.get("current_distance_nm")}
    elif t == "rendezvous":
        extra = {"duration_min": ev.get("duration_min"), "min_distance_nm": ev.get("min_distance_nm")}
    elif t == "loitering":
        extra = {"center": _pt(ev.get("center"))}
    lon, lat = row.get("lon"), row.get("lat")
    if lon is None or lat is None:
        p = (line[-1] if line else None) or _pt(ev.get("center")) or _pt(ev.get("to")) or _pt(ev.get("this_fix"))
        if not p:
            return None
        lon, lat = p
    return {"id": row["id"], "mmsi": row["mmsi"], "type": t, "severity": row["severity"], "status": row["status"],
            "t": row["detected_at"].isoformat(), "lat": round(float(lat), 6), "lon": round(float(lon), 6),
            "summary": ev.get("summary"), "other_mmsi": ev.get("other_mmsi"), "line": line,
            "claim": claim_of.get(row["id"]), **{k: v for k, v in extra.items() if v is not None}}


EVENT_SQL = """
    SELECT id, mmsi, type, severity, status, detected_at, evidence,
           ST_Y(geom::geometry) AS lat, ST_X(geom::geometry) AS lon
    FROM anomalies WHERE {where} AND window_end >= %(s)s AND window_start <= %(e)s
    ORDER BY detected_at DESC LIMIT %(n)s"""

CITED_SQL = """
    SELECT id, mmsi, type, severity, status, detected_at, evidence,
           ST_Y(geom::geometry) AS lat, ST_X(geom::geometry) AS lon
    FROM anomalies WHERE id = ANY(%(ids)s) LIMIT %(n)s"""


async def _names(conn: Conn, mmsi: list[int]) -> dict[int, str]:
    if not mmsi:
        return {}
    cur = await conn.execute("SELECT mmsi, name FROM vessels WHERE mmsi = ANY(%s)", (mmsi,))
    return {r["mmsi"]: r["name"] for r in await cur.fetchall() if r["name"]}


def _near(fixes: list[Fix], at: datetime, span: timedelta) -> list[Fix]:
    return [f for f in fixes if at - span <= f.t <= at + span]


async def _highlights(conn: Conn, report: dict[str, Any], start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Where each ship a claim singles out was: at the speed fix it was cited for, or its latest position."""
    out: list[dict[str, Any]] = []
    for c in report.get("claims") or []:
        evd = c.get("evidence") or {}
        q, p = evd.get("sql_query_id"), evd.get("params") or {}
        m = p.get("mmsi")
        if q not in ("speed_fix", "risk") or not isinstance(m, int) or len(out) >= 16:
            continue
        if q == "speed_fix":
            at = _dt(p["t"])
            fixes = await fetch_fixes(conn, m, at - timedelta(minutes=2), at + timedelta(minutes=2))
            fix = min(fixes, key=lambda f: abs((f.t - at).total_seconds()), default=None)
            label = f"{p.get('knots')} kn"
        else:
            fixes = await fetch_fixes(conn, m, end - timedelta(hours=6), end, 60)
            fix = fixes[-1] if fixes else None
            label = f"risk {p.get('level') or ''} {p.get('score')}".strip()
        if fix:
            out.append({"mmsi": m, "name": p.get("name"), "kind": "speed" if q == "speed_fix" else "risk",
                        "label": label, "claim": c["id"], "lat": round(fix.lat, 6), "lon": round(fix.lon, 6),
                        "t": fix.t.isoformat(), "cog": fix.cog})
    return out


async def investigation_map(conn: Conn, inv: dict[str, Any]) -> dict[str, Any]:
    report = inv.get("report") or {}
    win = report.get("window") or {}
    end = _dt(win["end"]) if win.get("end") else inv["created_at"]
    start = _dt(win["start"]) if win.get("start") else end - timedelta(hours=24)
    span = (end - start).total_seconds()
    mode = report.get("mode") or ("fleet" if not inv.get("mmsi") else "vessel")
    claim_of: dict[int, str] = {}
    for c in report.get("claims") or []:
        evd = c.get("evidence") or {}
        if evd.get("sql_query_id") == "anomaly" and isinstance((evd.get("params") or {}).get("id"), int):
            claim_of[evd["params"]["id"]] = c["id"]
    subjects = [int(m) for m in (inv.get("mmsi") or [])][:MAX_SUBJECTS]
    out: dict[str, Any] = {"mode": mode, "window": {"start": start.isoformat(), "end": end.isoformat()},
                           "focus": (report.get("answer") or {}).get("focus") or [], "vessels": [], "events": [],
                           "nearby_checks": [], "ports": [], "areas": []}

    # Fleet part: the area that was searched and the findings inside it.
    regions: list[str] = []
    for fs in [report.get("scope")] + [t.get("scope") for t in (report.get("fleet_scopes") or [])]:
        for r in (fs or {}).get("regions") or []:
            if r not in regions:
                regions.append(r)
    table = fleet.region_table()
    for r in regions:
        if r in table:
            out["areas"].append({"id": r, "name": table[r]["name"], "boxes": table[r]["boxes"]})
    # Findings the report cites (fleet questions list the most severe ones), wherever they are.
    if claim_of:
        cur = await conn.execute(CITED_SQL, {"ids": list(claim_of), "n": MAX_EVENTS})
        rows = sorted(await cur.fetchall(), key=lambda r: -SEVERITY_RANK.get(r["severity"], 0))
        out["events"] += [e for e in (_event(r, claim_of) for r in rows) if e]
    # Ships a fleet answer names with a value (fastest / slowest speed fix, highest risk): plot them.
    out["highlights"] = [h for h in await _highlights(conn, report, start, end) if h["mmsi"] not in subjects]

    # Ship part: tracks, findings, partners, nearby-ship checks, port calls.
    if subjects:
        cur = await conn.execute(EVENT_SQL.format(where="mmsi = ANY(%(m)s)"),
                                 {"m": subjects, "s": start, "e": end, "n": MAX_EVENTS})
        seen = {e["id"] for e in out["events"]}
        out["events"] += [e for e in (_event(r, claim_of) for r in await cur.fetchall()) if e and e["id"] not in seen]
        for m in subjects:
            fixes = await fetch_fixes(conn, m, start, end, bucket_for(span))
            t = track(fixes)
            last = fixes[-1] if fixes else None
            out["vessels"].append({"mmsi": m, "role": "subject", "track": t,
                                   "last": {"lat": last.lat, "lon": last.lon, "t": last.t.isoformat(),
                                            "sog": last.sog, "cog": last.cog} if last else None})
        partners: dict[int, list[dict[str, Any]]] = {}
        for e in out["events"]:
            if e["mmsi"] in subjects and isinstance(e.get("other_mmsi"), int) and e["other_mmsi"] not in subjects:
                partners.setdefault(e["other_mmsi"], []).append(e)
        for run in report.get("agent_runs") or []:
            for s in run.get("steps") or []:
                if s.get("action") != "find_nearby_vessels" or not s.get("args"):
                    continue
                a, obs = s["args"], s.get("observation") or {}
                out["nearby_checks"].append({"lat": a.get("lat"), "lon": a.get("lon"), "radius_nm": a.get("radius_nm", 1),
                                             "found": obs.get("nearby_vessels", 0), "mmsi": obs.get("mmsi") or []})
                for nm in obs.get("mmsi") or []:
                    if isinstance(nm, int) and nm not in subjects:
                        partners.setdefault(nm, [])
        for pm, evs in list(partners.items())[:MAX_PARTNERS]:
            fixes = await fetch_fixes(conn, pm, start, end, bucket_for(span))
            if evs:  # around the finding they share with the subject
                at = _dt(evs[0]["t"])
                fixes = _near(fixes, at, timedelta(minutes=90)) or fixes[-60:]
            elif out["nearby_checks"] and fixes:  # around its closest point to the stop it was found near
                c = out["nearby_checks"][0]
                closest = min(fixes, key=lambda f: (f.lat - c["lat"]) ** 2 + (f.lon - c["lon"]) ** 2)
                fixes = _near(fixes, closest.t, timedelta(minutes=45))
            last = fixes[-1] if fixes else None
            out["vessels"].append({"mmsi": pm, "role": "partner" if evs else "nearby", "track": track(fixes, 200),
                                   "events": [e["id"] for e in evs],
                                   "last": {"lat": last.lat, "lon": last.lon, "t": last.t.isoformat(),
                                            "sog": last.sog, "cog": last.cog} if last else None})
        cur = await conn.execute("""
            SELECT p.name, ST_Y(p.center::geometry) AS lat, ST_X(p.center::geometry) AS lon, c.mmsi, c.arrival,
                   c.departure, c.dwell_minutes
            FROM port_calls c JOIN ports p ON p.id = c.port_id
            WHERE c.mmsi = ANY(%s) AND c.arrival <= %s AND coalesce(c.departure, now()) >= %s AND p.center IS NOT NULL
            ORDER BY c.arrival""", (subjects, end, start))
        out["ports"] = [{"name": r["name"], "lat": r["lat"], "lon": r["lon"], "mmsi": r["mmsi"],
                         "arrival": r["arrival"].isoformat(),
                         "departure": r["departure"].isoformat() if r["departure"] else None,
                         "dwell_minutes": r["dwell_minutes"]} for r in await cur.fetchall()]

    names = await _names(conn, [v["mmsi"] for v in out["vessels"]] + [e["mmsi"] for e in out["events"]])
    for v in out["vessels"]:
        v["name"] = names.get(v["mmsi"])
    for e in out["events"]:
        e["name"] = names.get(e["mmsi"])
    return out
