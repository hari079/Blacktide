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
          evidence_ids: list[str] | None = None, metric: str | None = None) -> Draft:
    d = {"kind": kind, "text": text, "value": value, "verify": verify, "source": source, "section": section,
         "evidence_ids": evidence_ids or []}
    if metric:
        d["metric"] = metric
    return d


async def rows(conn: Conn, sql: str, params: Any = None) -> list[dict[str, Any]]:
    cur = await conn.execute(sql, params)
    return await cur.fetchall()


# -- target resolution -------------------------------------------------------------------------
MMSI_RE = re.compile(r"(?<!\d)(\d{9})(?!\d)")
IMO_RE = re.compile(r"\bIMO\s*:?\s*(\d{7})\b", re.I)
QUOTED_RE = re.compile(r"[\"']([^\"']{3,40})[\"']")


async def resolve_vessels(conn: Conn, question: str | None, mmsi: list[int] | None,
                          strict_caps: bool = False) -> dict[str, Any]:
    """Find the vessels an investigation is about. Never guesses between ambiguous candidates.

    ``strict_caps``: the question is about an area or a group of ships, so a ship only counts as named
    when its whole name (4+ characters) is typed in capitals, as in "Did LINDANGER divert, or is the
    North Sea fleet slowing?". "North Sea" in title case never resolves to a ship called NORTH SEA."""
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
            if strict_caps:
                pick = [c for c in pick if len(str(c["name"]).strip()) >= 4 and str(c["name"]).isupper()
                        and re.search(r"(?<![A-Za-z0-9])" + re.escape(str(c["name"])) + r"(?![A-Za-z0-9])", q)]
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


# Each granular tool returns {"claims": [claim drafts], "facts": {...}, "observation": {...}}. The
# observation is the small summary a specialist's reasoner reads to decide what to call next; the
# claims become typed evidence items; the facts feed explainability and the plain-language answer.
Result = dict[str, Any]


def result(claims: list[Draft] | None = None, facts: dict[str, Any] | None = None,
           observation: dict[str, Any] | None = None) -> Result:
    return {"claims": claims or [], "facts": facts or {}, "observation": observation or {}}


# -- data quality ------------------------------------------------------------------------------
async def dq_positions(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> Result:
    """Report count, first and last fix, median reporting interval and flagged jumps in the window."""
    m = v["mmsi"]
    src = {"agent": "data_quality", "tool": "count_positions"}
    fixes = await rows(conn, """SELECT event_time, lat, lon, suspect_jump, is_late FROM vessel_positions
                                WHERE mmsi = %s AND event_time >= %s AND event_time < %s ORDER BY event_time""",
                       (m, start, end))
    claims: list[Draft] = []
    n = len(fixes)
    claims.append(draft("count", f"{n} position reports were received for MMSI {m} between {fmt_t(start)} and "
                                 f"{fmt_t(end)}.", n,
                        {"type": "position_count", "mmsi": m, "start": start.isoformat(), "end": end.isoformat(),
                         "expected": n}, src, "data_quality"))
    facts: dict[str, Any] = {"fixes": n}
    obs: dict[str, Any] = {"fixes": n}
    if n:
        for label, f in (("First", fixes[0]), ("Last", fixes[-1])):
            claims.append(draft("position", f"{label} position in the window: {fmt_t(f['event_time'])} at "
                                            f"{f['lat']:.5f}, {f['lon']:.5f}.",
                                {"t": f["event_time"].isoformat(), "lat": round(f["lat"], 5), "lon": round(f["lon"], 5)},
                                {"type": "fix_at", "mmsi": m, "t": f["event_time"].isoformat(), "lat": f["lat"],
                                 "lon": f["lon"]}, src, "data_quality", metric=f"position.{label.lower()}"))
        iv = [(b["event_time"] - a["event_time"]).total_seconds() for a, b in zip(fixes, fixes[1:], strict=False)]
        if iv:
            med = round(statistics.median(iv), 1)
            facts["median_interval_s"] = obs["median_interval_s"] = med
            obs["longest_silence_min"] = round(max(iv) / 60, 1)
            claims.append(draft("metric", f"Median interval between received reports: {med} s.", med,
                                {"type": "recompute", "metric": "median_interval_s", "mmsi": m,
                                 "start": start.isoformat(), "end": end.isoformat(), "value": med}, src,
                                "data_quality"))
        jumps = sum(1 for f in fixes if f["suspect_jump"])
        obs["flagged_jumps"] = jumps
        claims.append(draft("count", f"{jumps} of these reports were flagged as implausible position jumps at "
                                     "ingestion.", jumps,
                            {"type": "position_count", "mmsi": m, "start": start.isoformat(), "end": end.isoformat(),
                             "expected": jumps, "suspect_jump": True}, src, "data_quality"))
    return result(claims, facts, obs)


def dq_identity(v: dict[str, Any]) -> Result:
    """What the vessel broadcasts about itself: name, IMO, call sign, type and flag."""
    m = v["mmsi"]
    src = {"agent": "data_quality", "tool": "get_identity"}
    claims = []
    for field_, val in [("name", v["name"]), ("imo", v["imo"]), ("call_sign", v["call_sign"]),
                        ("vessel_class", v["vessel_class"]), ("flag_country", v["flag_country"])]:
        if val is not None:
            claims.append(draft("identity", f"MMSI {m} broadcasts {field_.replace('_', ' ')} {val}.", val,
                                {"type": "identity", "mmsi": m, "field": field_, "value": val}, src, "identity"))
    return result(claims, {}, {"fields": [c["verify"]["field"] for c in claims]})


async def dq_outages(conn: Conn, start: datetime, end: datetime) -> Result:
    """Periods in which AquaTrace itself received nothing, so silence is not blamed on the vessel."""
    src = {"agent": "data_quality", "tool": "check_feed_outages"}
    outages = await rows(conn, """
        WITH mm AS (SELECT time_bucket('1 minute', received_at) AS b FROM vessel_positions
                    WHERE received_at >= %s - interval '1 hour' AND received_at < %s GROUP BY 1),
             g AS (SELECT b, lead(b) OVER (ORDER BY b) AS nb FROM mm)
        SELECT b + interval '1 minute' AS start, nb AS end FROM g
        WHERE nb - b > interval '5 minutes' AND nb > %s AND b < %s ORDER BY b""", (start, end, start, end))
    claim = draft("count", f"{len(outages)} AquaTrace ingestion outage(s) of more than 5 minutes overlap the "
                           "window; silence during an outage is not attributed to the vessel.", len(outages),
                  {"type": "outages", "start": start.isoformat(), "end": end.isoformat(), "expected": len(outages)},
                  src, "data_quality")
    spans = [{"start": fmt_t(o["start"]), "end": fmt_t(o["end"])} for o in outages]
    return result([claim], {"outages": spans}, {"outages": len(outages)})


async def data_quality(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    """All data-quality tools in their fixed order (used when no reasoner is involved)."""
    parts = [dq_identity(v), await dq_positions(conn, v, start, end), await dq_outages(conn, start, end)]
    return merge(parts)


def merge(parts: list[Result]) -> dict[str, Any]:
    facts: dict[str, Any] = {}
    claims: list[Draft] = []
    for p in parts:
        claims += p["claims"]
        for k, val in p["facts"].items():
            if isinstance(val, dict) and isinstance(facts.get(k), dict):
                facts[k] = {**facts[k], **val}
            else:
                facts[k] = val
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


async def trajectory(conn: Conn, v: dict[str, Any], window: str, end: datetime, places: PlaceIndex,
                     cache: dict[Any, Any] | None = None) -> dict[str, Any]:
    """The analytics payload for one vessel and window, computed once per investigation."""
    key = ("trajectory", v["mmsi"], window, end.isoformat())
    if cache is not None and key in cache:
        return cache[key]  # type: ignore[no-any-return]
    payload, _ = await compute_vessel_analytics(conn, v["mmsi"], window, places, end=end)
    if cache is not None:
        cache[key] = payload
    return payload


def _stop_view(s: dict[str, Any]) -> dict[str, Any]:
    return {"start": fmt_t(s["start"]), "end": fmt_t(s["end"]), "duration_min": s["duration_min"],
            "lat": s["lat"], "lon": s["lon"], "kind": s.get("kind"),
            "in_port": bool(s.get("port")), "port": (s.get("port") or {}).get("name") if isinstance(s.get("port"), dict)
            else s.get("port")}


async def an_trajectory(conn: Conn, v: dict[str, Any], window: str, end: datetime, places: PlaceIndex,
                        cache: dict[Any, Any] | None = None) -> Result:
    """Distance, top and average speed and stops, measured on the cleaned track."""
    m = v["mmsi"]
    src = {"agent": "analytics", "tool": "trajectory_summary", "method": "aquatrace.trajectory.v1"}
    payload = await trajectory(conn, v, window, end, places, cache)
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
        n = len(payload["stops"])
        claims.append(draft("metric", f"{n} stops (SOG < 0.5 kn for >= 15 min) in the window.", n,
                            {"type": "recompute", "metric": "stops", "mmsi": m, "start": start.isoformat(),
                             "end": end.isoformat(), "value": n, "window": window}, src, "movement"))
    facts = {"metrics": {k: payload[k] for k in ("distance_nm", "max_speed_knots", "avg_speed_knots",
                                                 "straightness_index")},
             "time_by_state_min": payload["time_by_state_min"], "loitering": payload["loitering"],
             "stops": payload["stops"], "ais_gaps": payload["ais_gaps"]}
    obs = {"fixes": payload["data_completeness"]["fixes"], "distance_nm": payload["distance_nm"],
           "max_speed_knots": payload["max_speed_knots"], "avg_speed_knots": payload["avg_speed_knots"],
           "straightness_index": payload["straightness_index"], "ais_gaps": len(payload["ais_gaps"]),
           "stops": [_stop_view(s) for s in payload["stops"]][:6]}
    return result(claims, {"analytics": facts}, obs)


async def an_gaps(conn: Conn, v: dict[str, Any], window: str, end: datetime, places: PlaceIndex,
                  cache: dict[Any, Any] | None = None) -> Result:
    """Reception gaps in the track (silences longer than the expected reporting interval)."""
    m = v["mmsi"]
    src = {"agent": "analytics", "tool": "get_ais_gaps", "method": "aquatrace.trajectory.v1"}
    payload = await trajectory(conn, v, window, end, places, cache)
    start = payload["window_start"]
    n = len(payload["ais_gaps"])
    claims = []
    if payload["data_completeness"]["fixes"] >= 2:
        claims.append(draft("metric", f"{n} reception gaps in the window.", n,
                            {"type": "recompute", "metric": "ais_gaps", "mmsi": m, "start": start.isoformat(),
                             "end": end.isoformat(), "value": n, "window": window}, src, "movement"))
    longest = max((g.get("duration_min") or 0 for g in payload["ais_gaps"]), default=0)
    return result(claims, {}, {"gaps": n, "longest_gap_min": longest})


async def an_anomalies(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> Result:
    """Warnings recorded by the detectors for this vessel in the window, and the ones not recorded."""
    m = v["mmsi"]
    anomalies = await rows(conn, """
        SELECT id, type, severity, score, window_start, window_end, evidence, method, status FROM anomalies
        WHERE mmsi = %s AND window_end >= %s AND window_start < %s ORDER BY window_start""", (m, start, end))
    asrc = {"agent": "analytics", "tool": "list_anomalies"}
    claims: list[Draft] = []
    by_type: dict[str, int] = {}
    for a in anomalies:
        by_type[a["type"]] = by_type.get(a["type"], 0) + 1
        summary = a["evidence"].get("summary", a["type"])
        claims.append(draft("anomaly", f"Anomaly #{a['id']} ({a['type']}, {a['severity']}, {a['status']}): {summary}",
                            {"id": a["id"], "type": a["type"], "severity": a["severity"], "status": a["status"],
                             "score": None if a["score"] is None else float(a["score"]),
                             "detail": evidence_detail(a["evidence"]), "summary": summary},
                            {"type": "anomaly", "id": a["id"], "mmsi": m, "anomaly_type": a["type"],
                             "severity": a["severity"]}, {**asrc, "method": a["method"]}, "anomalies",
                            [f"anomaly:{a['id']}"]))
    for t in ("ais_gap", "position_jump", "rendezvous", "loitering", "speed_implausible", "identity_change"):
        if t not in by_type:
            claims.append(draft("absence", f"No {t.replace('_', ' ')} anomaly is recorded for this vessel in the window.",
                                0, {"type": "anomaly_count", "mmsi": m, "anomaly_type": t, "start": start.isoformat(),
                                    "end": end.isoformat(), "expected": 0}, asrc, "anomalies"))
    facts = {"anomalies": [{**a, "window_start": fmt_t(a["window_start"]), "window_end": fmt_t(a["window_end"])}
                           for a in anomalies]}
    return result(claims, {"analytics": facts}, {"anomalies": by_type})


async def an_risk(conn: Conn, v: dict[str, Any]) -> Result:
    """The latest fused risk score and what drove it."""
    m = v["mmsi"]
    risk_rows = await rows(conn, "SELECT * FROM risk_scores WHERE mmsi = %s", (m,))
    risk = risk_rows[0] if risk_rows else None
    if not risk:
        c = draft("absence", "No fused risk score has been computed for this vessel yet.", None,
                  {"type": "risk_absent", "mmsi": m}, {"agent": "analytics", "tool": "get_risk_score"}, "risk")
        return result([c], {"analytics": {"risk": None}}, {"risk": None})
    top = [c for c in risk["contributions"] if c.get("available") and c.get("contribution", 0) > 0][:3]
    drivers = ", ".join(f"{c['signal']} ({c['contribution']})" for c in top) or "no contributing signal"
    score = round(float(risk["risk_score"]), 4)
    c = draft("risk", f"Fused risk score {score} ({risk['level']}) computed "
                      f"{fmt_t(risk['computed_at'])}; main contributions: {drivers}.",
              {"score": score, "level": risk["level"], "drivers": [[x["signal"], x["contribution"]] for x in top]},
              {"type": "risk", "mmsi": m, "computed_at": risk["computed_at"].isoformat(), "score": score,
               "level": risk["level"]},
              {"agent": "analytics", "tool": "get_risk_score", "method": risk["method"],
               "model_versions": risk["model_versions"]}, "risk")
    facts = {"risk": {"score": float(risk["risk_score"]), "level": risk["level"], "contributions": risk["contributions"]}}
    return result([c], {"analytics": facts}, {"risk": {"score": score, "level": risk["level"]}})


async def analytics(conn: Conn, v: dict[str, Any], window: str, end: datetime, places: PlaceIndex) -> dict[str, Any]:
    """All analytics tools in their fixed order (used when no reasoner is involved)."""
    cache: dict[Any, Any] = {}
    payload = await trajectory(conn, v, window, end, places, cache)
    start = payload["window_start"]
    return merge([await an_trajectory(conn, v, window, end, places, cache),
                  await an_gaps(conn, v, window, end, places, cache),
                  await an_anomalies(conn, v, start, end), await an_risk(conn, v)])


# -- route intelligence ------------------------------------------------------------------------
async def ro_inspect(conn: Conn, v: dict[str, Any], window: str, end: datetime, places: PlaceIndex,
                     cache: dict[Any, Any] | None = None) -> Result:
    """Shape of the track: how straight it is, where it stopped (in port or at sea), and its last fix."""
    payload = await trajectory(conn, v, window, end, places, cache)
    last_rows = await rows(conn, """SELECT event_time, lat, lon, cog_degrees, sog_knots FROM vessel_positions
                                    WHERE mmsi = %s AND event_time < %s ORDER BY event_time DESC LIMIT 1""",
                           (v["mmsi"], end))
    last = last_rows[0] if last_rows else None
    stops = [_stop_view(s) for s in payload["stops"]]
    obs = {"fixes": payload["data_completeness"]["fixes"], "straightness_index": payload["straightness_index"],
           "distance_nm": payload["distance_nm"], "stops_in_port": [s for s in stops if s["in_port"]][:4],
           "stops_at_sea": [s for s in stops if not s["in_port"]][:4],
           "last_fix": None if not last else {"t": fmt_t(last["event_time"]), "lat": round(last["lat"], 5),
                                              "lon": round(last["lon"], 5),
                                              "cog": None if last["cog_degrees"] is None else float(last["cog_degrees"]),
                                              "sog": None if last["sog_knots"] is None else float(last["sog_knots"])}}
    return result([], {}, obs)


async def ro_port_calls(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> Result:
    """Port calls overlapping the window (arrival, departure, port)."""
    m = v["mmsi"]
    src = {"agent": "route_intelligence", "tool": "query_port_calls"}
    calls = await rows(conn, """
        SELECT c.id, c.arrival, c.departure, c.dwell_minutes, c.kind, p.id AS port_id, p.name AS port
        FROM port_calls c JOIN ports p ON p.id = c.port_id
        WHERE c.mmsi = %s AND c.arrival < %s AND COALESCE(c.departure, c.arrival) >= %s ORDER BY c.arrival""",
        (m, end, start))
    claims = [draft("port_call", f"Port call at {c['port']} ({c['kind']}) from {fmt_t(c['arrival'])} to "
                                 f"{fmt_t(c['departure'])}.", {"port": c["port"], "arrival": c["arrival"].isoformat()},
                    {"type": "port_call", "id": c["id"], "mmsi": m, "port_id": c["port_id"],
                     "arrival": c["arrival"].isoformat()}, src, "route", [f"port_call:{c['id']}"]) for c in calls]
    return result(claims, {"route": {"port_calls": len(calls)}}, {"port_calls": [c["port"] for c in calls]})


async def ro_destinations(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> Result:
    """Destinations the crew declared over AIS in the window."""
    m = v["mmsi"]
    src = {"agent": "route_intelligence", "tool": "declared_destinations"}
    dests = await rows(conn, """SELECT observed_at, destination FROM vessel_static_history
                                WHERE mmsi = %s AND msg_type = 'ShipStaticData' AND observed_at >= %s
                                  AND observed_at < %s ORDER BY observed_at""", (m, start, end))
    claims = [draft("identity", f"Declared destination '{d['destination']}' broadcast at {fmt_t(d['observed_at'])}.",
                    d["destination"], {"type": "static_report", "mmsi": m, "observed_at": d["observed_at"].isoformat(),
                                       "field": "destination", "value": d["destination"]}, src, "route")
              for d in dests if d["destination"]]
    return result(claims, {}, {"destinations": sorted({d["destination"] for d in dests if d["destination"]})})


async def ro_lane(conn: Conn, v: dict[str, Any], end: datetime) -> Result:
    """How far the last fix is from usual same-direction traffic (lane model)."""
    from models import serving

    m = v["mmsi"]
    last_rows = await rows(conn, """SELECT event_time, lat, lon, cog_degrees FROM vessel_positions
                                    WHERE mmsi = %s AND event_time < %s ORDER BY event_time DESC LIMIT 1""", (m, end))
    last = last_rows[0] if last_rows else None
    if not last or last["cog_degrees"] is None:
        return result([], {}, {"lane": "no last fix with a course"})
    lane = serving.lane_deviation(last["lat"], last["lon"], float(last["cog_degrees"]))
    if not lane or not lane.get("available"):
        return result([], {}, {"lane": "lane model unavailable here"})
    c = draft("model_output", f"At its last fix ({fmt_t(last['event_time'])}) the vessel was "
                              f"{lane['deviation_km']} km from the nearest same-direction traffic in "
                              f"{lane['model']} (calibration percentile {lane['percentile']}).",
              lane, {"type": "lane_recompute", "model": lane["model"], "version": lane["version"],
                     "lat": last["lat"], "lon": last["lon"], "cog": float(last["cog_degrees"]),
                     "deviation_km": lane["deviation_km"], "mmsi": m, "t": last["event_time"].isoformat()},
              {"agent": "route_intelligence", "tool": "lane_deviation", "model": f"{lane['model']}@{lane['version']}"},
              "route")
    return result([c], {"route": {"lane": lane}},
                  {"deviation_km": lane["deviation_km"], "percentile": lane["percentile"]})


async def ro_encounters(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> Result:
    """Close-encounter findings (rendezvous, collision risk) that involve the vessel."""
    m = v["mmsi"]
    enc = await rows(conn, """SELECT id, type, evidence->>'other_mmsi' AS other, window_start FROM anomalies
                              WHERE mmsi = %s AND type IN ('rendezvous', 'collision_risk')
                                AND window_end >= %s AND window_start < %s""", (m, start, end))
    c = draft("count", f"{len(enc)} close-encounter findings (rendezvous / collision risk) involve this "
                       "vessel in the window.", len(enc),
              {"type": "anomaly_count", "mmsi": m, "anomaly_types": ["rendezvous", "collision_risk"],
               "start": start.isoformat(), "end": end.isoformat(), "expected": len(enc)},
              {"agent": "route_intelligence", "tool": "list_close_encounters"}, "route",
              [f"anomaly:{e['id']}" for e in enc])
    found = [{"id": e["id"], "type": e["type"], "other_mmsi": e["other"]} for e in enc]
    return result([c], {"route": {"encounters": found}}, {"encounters": found[:6]})


NEARBY_SQL = """
    SELECT DISTINCT p.mmsi FROM vessel_positions p
    WHERE p.event_time >= %s AND p.event_time < %s AND p.mmsi <> %s
      AND ST_DWithin(p.geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)
    ORDER BY p.mmsi LIMIT 50"""


async def ro_nearby(conn: Conn, v: dict[str, Any], lat: float, lon: float, start: datetime, end: datetime,
                    radius_nm: float = 1.0) -> Result:
    """Other vessels that reported within ``radius_nm`` of a point (e.g. a stop at sea) in a time span:
    the check for a possible ship-to-ship transfer."""
    m = v["mmsi"]
    radius_nm = max(0.1, min(5.0, float(radius_nm)))
    lat, lon = round(float(lat), 5), round(float(lon), 5)
    found = [r["mmsi"] for r in await rows(conn, NEARBY_SQL, (start, end, m, lon, lat, radius_nm * 1852))]
    named = await rows(conn, "SELECT mmsi, name FROM vessels WHERE mmsi = ANY(%s)", (found,)) if found else []
    names = {r["mmsi"]: r["name"] for r in named}
    who = ", ".join(f"{names.get(x) or 'unnamed'} (MMSI {x})" for x in found[:4])
    text = (f"{len(found)} other vessel(s) reported within {radius_nm} nm of {lat:.5f}, {lon:.5f} between "
            f"{fmt_t(start)} and {fmt_t(end)}" + (f": {who}." if found else "."))
    c = draft("count", text, {"count": len(found), "others": found},
              {"type": "nearby_vessels", "mmsi": m, "lat": lat, "lon": lon, "radius_nm": radius_nm,
               "start": start.isoformat(), "end": end.isoformat(), "expected": len(found), "others": found},
              {"agent": "route_intelligence", "tool": "find_nearby_vessels"}, "route", metric=f"nearby.{lat},{lon}")
    return result([c], {"route": {"nearby": found}}, {"nearby_vessels": len(found), "mmsi": found[:6]})


async def route_intelligence(conn: Conn, v: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    """All route tools in their fixed order (used when no reasoner is involved)."""
    parts = [await ro_port_calls(conn, v, start, end), await ro_destinations(conn, v, start, end),
             await ro_lane(conn, v, end), await ro_encounters(conn, v, start, end)]
    return merge(parts)
