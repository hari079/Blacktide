"""Grounded tools used by the specialist agents.

Each tool queries the database / analytics layer for one vessel and a fixed window
(``start``..``end``, with ``end`` frozen at request time so the validator can recompute
exactly), and returns facts plus *claim drafts*. A claim draft carries the text, the
value, where it came from, and a ``verify`` spec that the validator executes
independently.
"""

from __future__ import annotations

import re
import statistics
from datetime import datetime
from typing import Any

import psycopg

from analytics.places import PlaceIndex
from analytics.service import compute_vessel_analytics

Conn = psycopg.AsyncConnection[dict[str, Any]]
Draft = dict[str, Any]


def fmt_t(t: datetime | str) -> str:
    return (t if isinstance(t, str) else t.isoformat()).replace("+00:00", "Z")


def draft(kind: str, text: str, value: Any, verify: dict[str, Any], source: dict[str, Any], section: str,
          evidence_ids: list[str] | None = None) -> Draft:
    return {"kind": kind, "text": text, "value": value, "verify": verify, "source": source, "section": section,
            "evidence_ids": evidence_ids or []}


async def rows(conn: Conn, sql: str, params: Any = None) -> list[dict[str, Any]]:
    cur = await conn.execute(sql, params)
    return await cur.fetchall()


# -- target resolution -------------------------------------------------------------------------
MMSI_RE = re.compile(r"(?<!\d)(\d{9})(?!\d)")
IMO_RE = re.compile(r"\bIMO\s*:?\s*(\d{7})\b", re.I)
QUOTED_RE = re.compile(r"[\"']([^\"']{3,40})[\"']")


async def resolve_vessels(conn: Conn, question: str | None, mmsi: list[int] | None) -> dict[str, Any]:
    """Find the vessels an investigation is about. Never guesses between ambiguous candidates."""
    found: list[int] = list(mmsi or [])
    method = "mmsi given" if found else None
    q = question or ""
    if not found:
        found = [int(m) for m in MMSI_RE.findall(q)]
        method = "MMSI in question" if found else None
    if not found:
        imos = [int(i) for i in IMO_RE.findall(q)]
        if imos:
            r = await rows(conn, "SELECT mmsi FROM vessels WHERE imo = ANY(%s) ORDER BY last_seen DESC", (imos,))
            found = [x["mmsi"] for x in r]
            method = "IMO in question"
    candidates: list[dict[str, Any]] = []
    if not found and q:
        names = QUOTED_RE.findall(q) or [q]
        for name in names:
            r = await rows(conn, """
                SELECT mmsi, name, word_similarity(name, upper(%s)) AS s FROM vessels
                WHERE name IS NOT NULL AND upper(%s) %%> name ORDER BY s DESC, last_seen DESC LIMIT 5""",
                (name, name))
            candidates += [dict(x) for x in r if x["s"] >= 0.6]
        exact = [c for c in candidates if c["s"] >= 0.99]
        pick = exact or candidates
        if not QUOTED_RE.findall(q):
            # Unquoted: the whole name must appear as words in the question, so "interesting" never
            # matches a ship called ING. Near misses stay as hints.
            pick = [c for c in pick if len(str(c["name"]).strip()) >= 3 and
                    re.search(r"(?<![A-Z0-9])" + re.escape(str(c["name"]).upper()) + r"(?![A-Z0-9])", q.upper())]
            # Ships are also named PATH, DESTINATION, ... Prefer a name written in capitals or Title Case, as
            # people type ship names, then names of more than one word.
            typed = [c for c in pick if str(c["name"]) in q or str(c["name"]).title() in q]
            pick = typed or pick
            if len({c["mmsi"] for c in pick}) > 1:
                pick = [c for c in pick if " " in str(c["name"]).strip()] or pick
        if len({c["mmsi"] for c in pick}) == 1:
            found, method = [pick[0]["mmsi"]], f"vessel name match '{pick[0]['name']}'"
    if not found:
        return {"vessels": [], "method": None,
                "ambiguous": sorted({(c["mmsi"], c["name"]) for c in candidates})[:10]}
    vs = await rows(conn, """SELECT mmsi, name, imo, call_sign, vessel_class, ship_type_label, flag_country,
                                    flag_iso2, length_m, information_level, first_seen, last_seen
                             FROM vessels WHERE mmsi = ANY(%s)""", (found[:5],))
    return {"vessels": vs, "method": method, "ambiguous": []}


# -- data quality ------------------------------------------------------------------------------
async def data_quality(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    m = v["mmsi"]
    src = {"agent": "data_quality", "tool": "data_quality"}
    fixes = await rows(conn, """SELECT event_time, lat, lon, suspect_jump, is_late FROM vessel_positions
                                WHERE mmsi = %s AND event_time >= %s AND event_time < %s ORDER BY event_time""",
                       (m, start, end))
    outages = await rows(conn, """
        WITH mm AS (SELECT time_bucket('1 minute', received_at) AS b FROM vessel_positions
                    WHERE received_at >= %s - interval '1 hour' AND received_at < %s GROUP BY 1),
             g AS (SELECT b, lead(b) OVER (ORDER BY b) AS nb FROM mm)
        SELECT b + interval '1 minute' AS start, nb AS end FROM g
        WHERE nb - b > interval '5 minutes' AND nb > %s AND b < %s ORDER BY b""", (start, end, start, end))
    claims: list[Draft] = []
    ident_fields = [("name", v["name"]), ("imo", v["imo"]), ("call_sign", v["call_sign"]),
                    ("vessel_class", v["vessel_class"]), ("flag_country", v["flag_country"])]
    for field_, val in ident_fields:
        if val is not None:
            claims.append(draft("identity", f"MMSI {m} broadcasts {field_.replace('_', ' ')} {val}.", val,
                                {"type": "identity", "mmsi": m, "field": field_, "value": val}, src, "identity"))
    n = len(fixes)
    claims.append(draft("count", f"{n} position reports were received for MMSI {m} between {fmt_t(start)} and "
                                 f"{fmt_t(end)}.", n,
                        {"type": "position_count", "mmsi": m, "start": start.isoformat(), "end": end.isoformat(),
                         "expected": n}, src, "data_quality"))
    facts: dict[str, Any] = {"fixes": n, "outages": [{"start": fmt_t(o["start"]), "end": fmt_t(o["end"])} for o in outages]}
    if n:
        for label, f in (("First", fixes[0]), ("Last", fixes[-1])):
            claims.append(draft("position", f"{label} position in the window: {fmt_t(f['event_time'])} at "
                                            f"{f['lat']:.5f}, {f['lon']:.5f}.",
                                {"t": f["event_time"].isoformat(), "lat": round(f["lat"], 5), "lon": round(f["lon"], 5)},
                                {"type": "fix_at", "mmsi": m, "t": f["event_time"].isoformat(), "lat": f["lat"],
                                 "lon": f["lon"]}, src, "data_quality"))
        iv = [(b["event_time"] - a["event_time"]).total_seconds() for a, b in zip(fixes, fixes[1:], strict=False)]
        if iv:
            med = round(statistics.median(iv), 1)
            facts["median_interval_s"] = med
            claims.append(draft("metric", f"Median interval between received reports: {med} s.", med,
                                {"type": "recompute", "metric": "median_interval_s", "mmsi": m,
                                 "start": start.isoformat(), "end": end.isoformat(), "value": med}, src,
                                "data_quality"))
        jumps = sum(1 for f in fixes if f["suspect_jump"])
        claims.append(draft("count", f"{jumps} of these reports were flagged as implausible position jumps at "
                                     "ingestion.", jumps,
                            {"type": "position_count", "mmsi": m, "start": start.isoformat(), "end": end.isoformat(),
                             "expected": jumps, "suspect_jump": True}, src, "data_quality"))
    claims.append(draft("count", f"{len(outages)} AquaTrace ingestion outage(s) of more than 5 minutes overlap the "
                                 "window; silence during an outage is not attributed to the vessel.", len(outages),
                        {"type": "outages", "start": start.isoformat(), "end": end.isoformat(),
                         "expected": len(outages)}, src, "data_quality"))
    return {"facts": facts, "claims": claims}


# -- analytics ---------------------------------------------------------------------------------
_DETAIL_KEYS = ("other_mmsi", "duration_s", "duration_min", "distance_nm", "implied_speed_knots", "min_distance_nm",
                "max_radius_nm", "field", "before", "after", "destination_port", "distance_to_port_nm", "ongoing")


def evidence_detail(ev: dict[str, Any]) -> dict[str, Any]:
    """The handful of evidence numbers a plain-language sentence needs, copied from the anomaly row."""
    out = {k: ev[k] for k in _DETAIL_KEYS if ev.get(k) is not None}
    cpa = ev.get("cpa") or {}
    for k in ("cpa_nm", "tcpa_min", "current_distance_nm"):
        if cpa.get(k) is not None:
            out[k] = cpa[k]
    return out


async def analytics(conn: Conn, v: dict[str, Any], window: str, end: datetime, places: PlaceIndex) -> dict[str, Any]:
    m = v["mmsi"]
    src = {"agent": "analytics", "tool": "compute_vessel_analytics", "method": "aquatrace.trajectory.v1"}
    payload, _ = await compute_vessel_analytics(conn, m, window, places, end=end)
    start = payload["window_start"]
    claims: list[Draft] = []
    if payload["data_completeness"]["fixes"] >= 2:
        for metric, label, unit in (("distance_nm", "Distance travelled (observed segments, gaps excluded)", "nm"),
                                    ("max_speed_knots", "Maximum reported speed", "kn"),
                                    ("avg_speed_knots", "Average reported speed", "kn")):
            val = payload[metric]
            if val is None:
                continue
            claims.append(draft("metric", f"{label}: {val} {unit}.", val,
                                {"type": "recompute", "metric": metric, "mmsi": m, "start": start.isoformat(),
                                 "end": end.isoformat(), "value": val, "window": window}, src, "movement"))
        for metric, label in (("stops", "stops (SOG < 0.5 kn for >= 15 min)"), ("ais_gaps", "reception gaps")):
            n = len(payload[metric])
            claims.append(draft("metric", f"{n} {label} in the window.", n,
                                {"type": "recompute", "metric": metric, "mmsi": m, "start": start.isoformat(),
                                 "end": end.isoformat(), "value": n, "window": window}, src, "movement"))
    anomalies = await rows(conn, """
        SELECT id, type, severity, score, window_start, window_end, evidence, method, status FROM anomalies
        WHERE mmsi = %s AND window_end >= %s AND window_start < %s ORDER BY window_start""", (m, start, end))
    asrc = {"agent": "analytics", "tool": "anomalies"}
    by_type: dict[str, int] = {}
    for a in anomalies:
        by_type[a["type"]] = by_type.get(a["type"], 0) + 1
        summary = a["evidence"].get("summary", a["type"])
        claims.append(draft("anomaly", f"Anomaly #{a['id']} ({a['type']}, {a['severity']}, {a['status']}): {summary}",
                            {"id": a["id"], "type": a["type"], "severity": a["severity"], "status": a["status"],
                             "detail": evidence_detail(a["evidence"])},
                            {"type": "anomaly", "id": a["id"], "mmsi": m, "anomaly_type": a["type"],
                             "severity": a["severity"]}, {**asrc, "method": a["method"]}, "anomalies",
                            [f"anomaly:{a['id']}"]))
    for t in ("ais_gap", "position_jump", "rendezvous", "loitering", "speed_implausible", "identity_change"):
        if t not in by_type:
            claims.append(draft("absence", f"No {t.replace('_', ' ')} anomaly is recorded for this vessel in the window.",
                                0, {"type": "anomaly_count", "mmsi": m, "anomaly_type": t, "start": start.isoformat(),
                                    "end": end.isoformat(), "expected": 0}, asrc, "anomalies"))
    risk_rows = await rows(conn, "SELECT * FROM risk_scores WHERE mmsi = %s", (m,))
    risk = risk_rows[0] if risk_rows else None
    if risk:
        top = [c for c in risk["contributions"] if c.get("available") and c.get("contribution", 0) > 0][:3]
        drivers = ", ".join(f"{c['signal']} ({c['contribution']})" for c in top) or "no contributing signal"
        claims.append(draft("risk", f"Fused risk score {round(float(risk['risk_score']), 4)} ({risk['level']}) computed "
                                    f"{fmt_t(risk['computed_at'])}; main contributions: {drivers}.",
                            {"score": round(float(risk["risk_score"]), 4), "level": risk["level"]},
                            {"type": "risk", "mmsi": m, "computed_at": risk["computed_at"].isoformat(),
                             "score": round(float(risk["risk_score"]), 4), "level": risk["level"]},
                            {"agent": "analytics", "tool": "risk_scores", "method": risk["method"],
                             "model_versions": risk["model_versions"]}, "risk"))
    else:
        claims.append(draft("absence", "No fused risk score has been computed for this vessel yet.", None,
                            {"type": "risk_absent", "mmsi": m}, {"agent": "analytics", "tool": "risk_scores"}, "risk"))
    facts = {"metrics": {k: payload[k] for k in ("distance_nm", "max_speed_knots", "avg_speed_knots",
                                                 "straightness_index")},
             "anomalies": [{**a, "window_start": fmt_t(a["window_start"]), "window_end": fmt_t(a["window_end"])}
                           for a in anomalies],
             "risk": None if not risk else {"score": float(risk["risk_score"]), "level": risk["level"],
                                            "contributions": risk["contributions"]},
             "time_by_state_min": payload["time_by_state_min"], "loitering": payload["loitering"],
             "stops": payload["stops"], "ais_gaps": payload["ais_gaps"]}
    return {"facts": facts, "claims": claims}


# -- route intelligence ------------------------------------------------------------------------
async def route_intelligence(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    from models import serving

    m = v["mmsi"]
    src = {"agent": "route_intelligence"}
    claims: list[Draft] = []
    calls = await rows(conn, """
        SELECT c.id, c.arrival, c.departure, c.dwell_minutes, c.kind, p.id AS port_id, p.name AS port
        FROM port_calls c JOIN ports p ON p.id = c.port_id
        WHERE c.mmsi = %s AND c.arrival < %s AND COALESCE(c.departure, c.arrival) >= %s ORDER BY c.arrival""",
        (m, end, start))
    for c in calls:
        claims.append(draft("port_call", f"Port call at {c['port']} ({c['kind']}) from {fmt_t(c['arrival'])} to "
                                         f"{fmt_t(c['departure'])}.", {"port": c["port"], "arrival": c["arrival"].isoformat()},
                            {"type": "port_call", "id": c["id"], "mmsi": m, "port_id": c["port_id"],
                             "arrival": c["arrival"].isoformat()}, {**src, "tool": "port_calls"}, "route",
                            [f"port_call:{c['id']}"]))
    dests = await rows(conn, """SELECT observed_at, destination FROM vessel_static_history
                                WHERE mmsi = %s AND msg_type = 'ShipStaticData' AND observed_at >= %s
                                  AND observed_at < %s ORDER BY observed_at""", (m, start, end))
    for d in dests:
        if d["destination"]:
            claims.append(draft("identity", f"Declared destination '{d['destination']}' broadcast at "
                                            f"{fmt_t(d['observed_at'])}.", d["destination"],
                                {"type": "static_report", "mmsi": m, "observed_at": d["observed_at"].isoformat(),
                                 "field": "destination", "value": d["destination"]}, {**src, "tool": "static_history"},
                                "route"))
    last_rows = await rows(conn, """SELECT event_time, lat, lon, cog_degrees FROM vessel_positions
                                    WHERE mmsi = %s AND event_time < %s ORDER BY event_time DESC LIMIT 1""", (m, end))
    last = last_rows[0] if last_rows else None
    facts: dict[str, Any] = {"port_calls": len(calls)}
    if last and last["cog_degrees"] is not None:
        lane = serving.lane_deviation(last["lat"], last["lon"], float(last["cog_degrees"]))
        if lane and lane.get("available"):
            facts["lane"] = lane
            claims.append(draft("model_output", f"At its last fix ({fmt_t(last['event_time'])}) the vessel was "
                                                f"{lane['deviation_km']} km from the nearest same-direction traffic in "
                                                f"{lane['model']} (calibration percentile {lane['percentile']}).",
                                lane, {"type": "lane_recompute", "model": lane["model"], "version": lane["version"],
                                       "lat": last["lat"], "lon": last["lon"], "cog": float(last["cog_degrees"]),
                                       "deviation_km": lane["deviation_km"], "mmsi": m,
                                       "t": last["event_time"].isoformat()},
                                {**src, "tool": "lane_deviation", "model": f"{lane['model']}@{lane['version']}"}, "route"))
    enc = await rows(conn, """SELECT id, type, evidence->>'other_mmsi' AS other, window_start FROM anomalies
                              WHERE mmsi = %s AND type IN ('rendezvous', 'collision_risk')
                                AND window_end >= %s AND window_start < %s""", (m, start, end))
    facts["encounters"] = [{"id": e["id"], "type": e["type"], "other_mmsi": e["other"]} for e in enc]
    claims.append(draft("count", f"{len(enc)} close-encounter findings (rendezvous / collision risk) involve this "
                                 "vessel in the window.", len(enc),
                        {"type": "anomaly_count", "mmsi": m, "anomaly_types": ["rendezvous", "collision_risk"],
                         "start": start.isoformat(), "end": end.isoformat(), "expected": len(enc)},
                        {**src, "tool": "anomalies"}, "route", [f"anomaly:{e['id']}" for e in enc]))
    return {"facts": facts, "claims": claims}
