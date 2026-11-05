"""Explainable anomaly detectors (pure functions).

Every detector returns ``(findings, suppressed)``. A ``Finding`` always carries the rule
or model, its thresholds, the baseline it compared against (scope + sample size) and the
evidence fixes. A ``Suppressed`` entry records why something was *not* flagged
(insufficient baseline, coverage outage, vessel left the coverage area, ...), so the
run log can say how much was held back and why.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from analytics.baselines import BaselineSet
from analytics.encounters import cpa_tcpa, pair_analysis
from analytics.geo import angle_diff, haversine_nm
from analytics.trajectory import Fix, detect_loitering

PlaceLookup = Callable[[float, float], dict[str, Any] | None]

# Hard physical limits by class (knots). Rule-based: no baseline needed.
CLASS_SPEED_CAP = {"cargo": 35.0, "tanker": 30.0, "fishing": 35.0, "tug": 25.0}
# Large-hull classes cannot change SOG by many knots within seconds.
ACCEL_CLASSES = {"cargo", "tanker"}
COURSE_CLASSES = {"cargo", "tanker", "passenger"}
# Ferries (passenger) shuttle and reverse by design, so reversals are only flagged for these:
REVERSAL_CLASSES = {"cargo", "tanker"}
LOITER_EXEMPT = {"fishing", "pleasure", "tug", "sar", "military", "other"}
STS_EXEMPT = {"tug", "sar", "pleasure", "military", "fishing"}
# Ship-to-ship transfers and meaningful collision risk involve sea-going hulls; small craft
# (river boats, launches, yachts) pass and raft up closely as a matter of routine.
MIN_LENGTH_M = 50


@dataclass(slots=True)
class Finding:
    mmsi: int
    type: str
    severity: str
    score: float
    window_start: datetime
    window_end: datetime
    lat: float | None
    lon: float | None
    evidence: dict[str, Any]
    method: str
    dedupe_key: str


@dataclass(slots=True)
class Suppressed:
    type: str
    reason: str


@dataclass(slots=True)
class VesselContext:
    mmsi: int
    vessel_class: str | None
    area: str | None
    fixes: list[Fix]
    length_m: int | None = None
    static_history: list[dict[str, Any]] = field(default_factory=list)
    place: PlaceLookup = lambda lat, lon: None  # noqa: E731


Result = tuple[list[Finding], list[Suppressed]]


def _key(t: datetime) -> str:
    return t.replace(second=0, microsecond=0).isoformat()


def _sev(value: float, cuts: tuple[float, float, float]) -> str:
    lo, mid, hi = cuts
    return "high" if value >= hi else "medium" if value >= mid else "low" if value >= lo else "info"


# -- going dark -------------------------------------------------------------------------------
def detect_going_dark(ctx: VesselContext, gaps: Sequence[dict[str, Any]], baselines: BaselineSet) -> Result:
    """AIS silence longer than expected for this class and area.

    ``gaps`` come from ``trajectory.detect_gaps`` enriched by the worker with
    ``coverage_vessels`` (other vessels reporting within 20 nm of the last-known position
    during the silence), ``near_boundary`` (last fix within 15 nm of the subscribed area edge)
    and ``ingestion_outage_min`` (minutes of the silence during which AquaTrace itself received
    nothing from any vessel).
    """
    findings: list[Finding] = []
    suppressed: list[Suppressed] = []
    if not gaps:
        return findings, suppressed
    base, reason = baselines.get("report_interval_s", ctx.vessel_class, ctx.area)
    for g in gaps:
        if g.get("ingestion_outage_min"):
            suppressed.append(Suppressed("ais_gap", "AquaTrace ingestion outage during the silence "
                                                    "(we were not listening, so the vessel cannot be blamed)"))
            continue
        if g.get("near_boundary"):
            suppressed.append(Suppressed("ais_gap", "vessel was at the edge of the coverage area (left the box)"))
            continue
        if g.get("coverage_vessels") == 0:
            suppressed.append(Suppressed("ais_gap", "coverage outage: no other vessel reported within 20 nm"))
            continue
        if base is None:
            suppressed.append(Suppressed("ais_gap", reason))
            continue
        threshold_s = max(1800.0, 3 * (base.p99 or 0))
        dur_s = g["duration_min"] * 60
        if dur_s <= threshold_s:
            continue
        start, end = datetime.fromisoformat(g["start"]), datetime.fromisoformat(g["end"])
        ongoing = g.get("ongoing", False)
        jump = (g.get("implied_speed_knots") or 0) > 60
        findings.append(Finding(
            mmsi=ctx.mmsi, type="ais_gap", severity=_sev(dur_s, (threshold_s, 7200, 21600)),
            score=round(min(1.0, dur_s / (4 * threshold_s)), 3), window_start=start, window_end=end,
            lat=g["last_known"]["lat"], lon=g["last_known"]["lon"], method="rule.ais_gap.v1",
            dedupe_key=f"ais_gap:{ctx.mmsi}:{_key(start)}",
            evidence={
                "summary": (f"No AIS position for {g['duration_min']:.0f} min"
                            + (" (still silent)" if ongoing else "")
                            + f" while {g['coverage_vessels']} other vessels were received nearby"
                            + ("; position jumped across the silence" if jump else "")),
                "ongoing": ongoing,
                "rule": "silence > max(30 min, 3 x p99 reporting interval for class/area) "
                        "and other vessels received within 20 nm",
                "threshold_s": round(threshold_s), "duration_s": round(dur_s),
                "baseline": base.evidence(), "coverage_vessels_nearby": g["coverage_vessels"],
                "last_known": g["last_known"], "resumed": g.get("resumed"), "distance_nm": g.get("distance_nm"),
                "implied_speed_knots": g.get("implied_speed_knots"),
                "silence_counted_from": g.get("silence_counted_from"), "note": g.get("note"),
            },
        ))
    return findings, suppressed


# -- position jumps / spoofing --------------------------------------------------------------------
def detect_position_jumps(ctx: VesselContext) -> Result:
    pts = ctx.fixes
    jumps = [(pts[i - 1], pts[i]) for i in range(1, len(pts)) if pts[i].suspect_jump]
    if not jumps:
        return [], []
    # Two transmitters sharing one MMSI: positions alternate between two distant clusters.
    if len(jumps) >= 4:
        far = [haversine_nm(a.lat, a.lon, b.lat, b.lon) for a, b in jumps]
        if statistics.median(far) > 20:
            a0, b0 = jumps[0]
            day = a0.t.date().isoformat()
            return [Finding(
                mmsi=ctx.mmsi, type="mmsi_collision", severity="medium", score=round(min(1.0, len(jumps) / 10), 3),
                window_start=jumps[0][0].t, window_end=jumps[-1][1].t, lat=b0.lat, lon=b0.lon,
                method="rule.mmsi_collision.v1", dedupe_key=f"mmsi_collision:{ctx.mmsi}:{day}",
                evidence={
                    "summary": (f"{len(jumps)} implausible position jumps (median {statistics.median(far):.0f} nm): "
                                "positions alternate as if two transmitters share this MMSI, or one is spoofed"),
                    "rule": ">= 4 suspect jumps with median jump distance > 20 nm",
                    "jumps": [{"from": a.evidence(), "to": b.evidence(),
                               "distance_nm": round(haversine_nm(a.lat, a.lon, b.lat, b.lon), 1)}
                              for a, b in jumps[:10]],
                },
            )], []
    findings = []
    for a, b in jumps:
        dist = haversine_nm(a.lat, a.lon, b.lat, b.lon)
        dt_h = max((b.t - a.t).total_seconds(), 1) / 3600
        speed = dist / dt_h
        findings.append(Finding(
            mmsi=ctx.mmsi, type="position_jump", severity="high" if speed > 300 and dist > 10 else "medium",
            score=round(min(1.0, speed / 600), 3), window_start=a.t, window_end=b.t, lat=b.lat, lon=b.lon,
            method="rule.position_jump.v1", dedupe_key=f"position_jump:{ctx.mmsi}:{b.t.isoformat()}",
            evidence={"summary": f"Moved {dist:.1f} nm in {dt_h * 60:.1f} min ({speed:.0f} kn implied)",
                      "rule": "implied speed between consecutive fixes above class jump threshold (ingest)",
                      "from": a.evidence(), "to": b.evidence(), "distance_nm": round(dist, 2),
                      "implied_speed_knots": round(speed, 1)},
        ))
    return findings, []


# -- speed -----------------------------------------------------------------------------------
def _runs(flags: list[bool]) -> list[tuple[int, int]]:
    runs, start = [], None
    for i, f in enumerate([*flags, False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            runs.append((start, i - 1))
            start = None
    return runs


def detect_speed(ctx: VesselContext, baselines: BaselineSet) -> Result:
    findings: list[Finding] = []
    suppressed: list[Suppressed] = []
    pts = [p for p in ctx.fixes if p.sog is not None and not p.suspect_jump]
    if not pts:
        return findings, suppressed
    cap = CLASS_SPEED_CAP.get(ctx.vessel_class or "")
    if cap:
        for i, j in _runs([(p.sog or 0) > cap for p in pts]):
            peak = max(pts[i:j + 1], key=lambda p: p.sog or 0)
            findings.append(Finding(
                mmsi=ctx.mmsi, type="speed_implausible", severity="medium", score=round(min(1.0, (peak.sog or 0) / (2 * cap)), 3),
                window_start=pts[i].t, window_end=pts[j].t, lat=peak.lat, lon=peak.lon,
                method="rule.class_speed_cap.v1", dedupe_key=f"speed_implausible:{ctx.mmsi}:{_key(pts[i].t)}",
                evidence={"summary": f"Reported SOG {peak.sog} kn exceeds the physical cap for {ctx.vessel_class} ({cap} kn)",
                          "rule": f"SOG > {cap} kn for class {ctx.vessel_class}", "fixes": j - i + 1,
                          "peak": peak.evidence(), "first": pts[i].evidence(), "last": pts[j].evidence()},
            ))
    base, reason = baselines.get("sog_underway_knots", ctx.vessel_class, ctx.area)
    if base is None:
        suppressed.append(Suppressed("speed_unusual_for_class", reason))
        return findings, suppressed
    limit = max((base.p999 or 0) * 1.25, (base.p99 or 0) * 1.5)
    for i, j in _runs([(p.sog or 0) > limit and (not cap or (p.sog or 0) <= cap) for p in pts]):
        if pts[j].t - pts[i].t < timedelta(minutes=2):
            continue  # a single noisy report is not a behaviour
        peak = max(pts[i:j + 1], key=lambda p: p.sog or 0)
        findings.append(Finding(
            mmsi=ctx.mmsi, type="speed_unusual_for_class", severity="low",
            score=round(min(1.0, (peak.sog or 0) / (2 * limit)), 3), window_start=pts[i].t, window_end=pts[j].t,
            lat=peak.lat, lon=peak.lon, method="baseline.sog_underway.v1",
            dedupe_key=f"speed_unusual:{ctx.mmsi}:{_key(pts[i].t)}",
            evidence={"summary": f"Sustained {peak.sog} kn vs {base.vessel_class} p99.9 of {base.p999:.1f} kn",
                      "rule": "SOG > max(1.25 x p99.9, 1.5 x p99) of class/area baseline for >= 2 min",
                      "limit_knots": round(limit, 1), "baseline": base.evidence(),
                      "peak": peak.evidence(), "first": pts[i].evidence(), "last": pts[j].evidence()},
        ))
    return findings, suppressed


def detect_sudden_speed_change(ctx: VesselContext, min_delta: float = 8.0, rate_kn_per_min: float = 10.0) -> Result:
    if ctx.vessel_class not in ACCEL_CLASSES:
        return [], []
    findings = []
    pts = [p for p in ctx.fixes if p.sog is not None]
    for a, b in zip(pts, pts[1:], strict=False):
        dt = (b.t - a.t).total_seconds()
        if not 5 <= dt <= 120 or a.suspect_jump or b.suspect_jump:
            continue
        delta = (b.sog or 0) - (a.sog or 0)
        rate = abs(delta) / (dt / 60)
        if abs(delta) >= min_delta and rate >= rate_kn_per_min:
            findings.append(Finding(
                mmsi=ctx.mmsi, type="sudden_speed_change", severity="low", score=round(min(1.0, rate / 60), 3),
                window_start=a.t, window_end=b.t, lat=b.lat, lon=b.lon, method="rule.sudden_speed_change.v1",
                dedupe_key=f"sudden_speed_change:{ctx.mmsi}:{b.t.isoformat()}",
                evidence={"summary": f"SOG changed {delta:+.1f} kn in {dt:.0f} s ({rate:.0f} kn/min) for a {ctx.vessel_class}",
                          "rule": f"|dSOG| >= {min_delta} kn and >= {rate_kn_per_min} kn/min (large-hull classes)",
                          "from": a.evidence(), "to": b.evidence()},
            ))
    return findings, []


# -- course -----------------------------------------------------------------------------------
def detect_course(ctx: VesselContext, baselines: BaselineSet, window_min: int = 30, min_sog: float = 5.0) -> Result:
    if ctx.vessel_class not in COURSE_CLASSES:
        return [], []
    findings: list[Finding] = []
    suppressed: list[Suppressed] = []
    turns: list[tuple[Fix, Fix, float]] = []
    pts = [p for p in ctx.fixes if p.cog is not None and (p.sog or 0) > min_sog]
    for a, b in zip(pts, pts[1:], strict=False):
        if (b.t - a.t).total_seconds() <= 600:
            d = angle_diff(a.cog or 0, b.cog or 0)
            if abs(d) >= 30:
                turns.append((a, b, d))
    for a, b, d in turns:
        if abs(d) >= 150 and ctx.vessel_class in REVERSAL_CLASSES:
            findings.append(Finding(
                mmsi=ctx.mmsi, type="course_reversal", severity="low", score=round(abs(d) / 180, 3),
                window_start=a.t, window_end=b.t, lat=b.lat, lon=b.lon, method="rule.course_reversal.v1",
                dedupe_key=f"course_reversal:{ctx.mmsi}:{b.t.isoformat()}",
                evidence={"summary": f"Course changed {d:+.0f} deg within {(b.t - a.t).total_seconds():.0f} s at speed",
                          "rule": f"|dCOG| >= 150 deg between fixes <= 10 min apart, both SOG > {min_sog} kn",
                          "from": a.evidence(), "to": b.evidence()},
            ))
    # zig-zag: >= 4 alternating sharp turns inside a window, compared with the class baseline
    i = 0
    while i < len(turns):
        group = [t for t in turns[i:] if t[1].t - turns[i][1].t <= timedelta(minutes=window_min)]
        alternating = sum(1 for x, y in zip(group, group[1:], strict=False) if (x[2] > 0) != (y[2] > 0))
        if len(group) >= 4 and alternating >= 3:
            base, reason = baselines.get("sharp_turns_per_hour", ctx.vessel_class, ctx.area)
            per_hour = len(group) * 60 / window_min
            if base is None:
                suppressed.append(Suppressed("zigzag", reason))
            elif per_hour > (base.p99 or 0):
                first, last = group[0][1], group[-1][1]
                findings.append(Finding(
                    mmsi=ctx.mmsi, type="zigzag", severity="medium", score=round(min(1.0, per_hour / (3 * (base.p99 or 1))), 3),
                    window_start=group[0][0].t, window_end=last.t, lat=last.lat, lon=last.lon,
                    method="baseline.sharp_turns.v1", dedupe_key=f"zigzag:{ctx.mmsi}:{_key(first.t)}",
                    evidence={"summary": f"{len(group)} alternating sharp turns in {window_min} min "
                                         f"({per_hour:.0f}/h vs class p99 {base.p99:.1f}/h)",
                              "rule": "> class/area p99 sharp turns per hour, >= 3 sign alternations",
                              "baseline": base.evidence(),
                              "turns": [{"from": x.evidence(), "to": y.evidence(), "change_deg": round(d, 1)}
                                        for x, y, d in group]},
                ))
            i += len(group)
        else:
            i += 1
    return findings, suppressed


# -- loitering -------------------------------------------------------------------------------
def detect_loiter(ctx: VesselContext, gap_s: float) -> Result:
    if ctx.vessel_class in LOITER_EXEMPT:
        return [], []
    findings: list[Finding] = []
    suppressed: list[Suppressed] = []
    for ev in detect_loitering(ctx.fixes, gap_s):
        c = ev["center"]
        place = ctx.place(c["lat"], c["lon"])
        if place:
            suppressed.append(Suppressed("loitering", f"inside {place['kind']} '{place['name']}'"))
            continue
        start = datetime.fromisoformat(ev["start"])
        findings.append(Finding(
            mmsi=ctx.mmsi, type="loitering", severity="medium" if ctx.vessel_class else "low",
            score=round(min(1.0, ev["duration_min"] / 360), 3), window_start=start,
            window_end=datetime.fromisoformat(ev["end"]), lat=c["lat"], lon=c["lon"],
            method="rule.loitering.v1",
            dedupe_key=f"loitering:{ctx.mmsi}:{start.replace(minute=0, second=0, microsecond=0).isoformat()}",
            evidence={"summary": (f"Moving at {ev['mean_sog_knots']} kn on average but stayed within "
                                  f"{ev['max_radius_nm']} nm for {ev['duration_min']:.0f} min outside ports/anchorages"),
                      "rule": ">= 2 h within 1 nm radius, mean SOG >= 1 kn, not at anchor/moored/fishing status",
                      **ev},
        ))
    return findings, suppressed


# -- identity ---------------------------------------------------------------------------------
IDENTITY_FIELDS = {"imo": "medium", "name": "low", "call_sign": "low", "ship_type_code": "info"}


def detect_identity_change(ctx: VesselContext) -> Result:
    findings = []
    last: dict[str, dict[str, Any]] = {}
    for row in sorted(ctx.static_history, key=lambda r: r["observed_at"]):
        prev = last.get(row["msg_type"])
        last[row["msg_type"]] = row
        if prev is None:
            continue
        for fld, sev in IDENTITY_FIELDS.items():
            if prev[fld] is not None and row[fld] is not None and prev[fld] != row[fld]:
                t = row["observed_at"]
                findings.append(Finding(
                    mmsi=ctx.mmsi, type="identity_change", severity=sev, score={"medium": 0.6, "low": 0.3}.get(sev, 0.1),
                    window_start=prev["observed_at"], window_end=t, lat=None, lon=None,
                    method="rule.identity_change.v1", dedupe_key=f"identity_change:{ctx.mmsi}:{fld}:{t.isoformat()}",
                    evidence={"summary": f"Broadcast {fld} changed from {prev[fld]!r} to {row[fld]!r}",
                              "rule": "identity field differs between consecutive static reports of the same type",
                              "field": fld, "before": {"value": prev[fld], "observed_at": prev["observed_at"].isoformat()},
                              "after": {"value": row[fld], "observed_at": t.isoformat()},
                              "msg_type": row["msg_type"]},
                ))
    return findings, []


def detect_imo_conflicts(rows: Sequence[dict[str, Any]], min_nm: float = 10.0) -> Result:
    """Same IMO broadcast by different MMSIs at the same time, far apart (rows: imo, mmsi, lat, lon, event_time)."""
    by_imo: dict[int, list[dict[str, Any]]] = {}
    for r in rows:
        by_imo.setdefault(r["imo"], []).append(r)
    findings = []
    for imo, rs in by_imo.items():
        for i, a in enumerate(rs):
            for b in rs[i + 1:]:
                if a["mmsi"] == b["mmsi"]:
                    continue
                d = haversine_nm(a["lat"], a["lon"], b["lat"], b["lon"])
                dt = abs((a["event_time"] - b["event_time"]).total_seconds())
                if d < min_nm or dt > 3600:
                    continue
                for me, other in ((a, b), (b, a)):
                    findings.append(Finding(
                        mmsi=me["mmsi"], type="imo_conflict", severity="high", score=0.9,
                        window_start=min(a["event_time"], b["event_time"]), window_end=max(a["event_time"], b["event_time"]),
                        lat=me["lat"], lon=me["lon"], method="rule.imo_conflict.v1",
                        dedupe_key=f"imo_conflict:{me['mmsi']}:{other['mmsi']}:{imo}:{me['event_time'].date()}",
                        evidence={"summary": f"IMO {imo} is also broadcast by MMSI {other['mmsi']} {d:.0f} nm away",
                                  "rule": f"same IMO, different MMSI, >= {min_nm} nm apart within 1 h",
                                  "imo": imo, "this": {k: str(v) for k, v in me.items()},
                                  "other": {k: str(v) for k, v in other.items()}, "distance_nm": round(d, 1)},
                    ))
    return findings, []


# -- destination ------------------------------------------------------------------------------
def detect_destination_inconsistency(ctx: VesselContext, port: dict[str, Any] | None, hours: float = 3.0) -> Result:
    """Moving consistently away from the declared destination port (only for an unambiguous port match)."""
    if not port or len(ctx.fixes) < 2:
        return [], []
    end = ctx.fixes[-1]
    recent = [p for p in ctx.fixes if p.t >= end.t - timedelta(hours=hours)]
    if len(recent) < 2:
        return [], []
    start = recent[0]
    moved = haversine_nm(start.lat, start.lon, end.lat, end.lon)
    d0 = haversine_nm(start.lat, start.lon, port["lat"], port["lon"])
    d1 = haversine_nm(end.lat, end.lon, port["lat"], port["lon"])
    if moved < 20 or d1 < 50 or d1 - d0 < 0.8 * moved:
        return [], []
    return [Finding(
        mmsi=ctx.mmsi, type="destination_inconsistency", severity="low", score=round(min(1.0, (d1 - d0) / 100), 3),
        window_start=start.t, window_end=end.t, lat=end.lat, lon=end.lon, method="rule.destination_heading.v1",
        dedupe_key=f"destination_inconsistency:{ctx.mmsi}:{port['id']}:{start.t.date()}",
        evidence={"summary": f"Declared destination {port['name']} but moved {moved:.0f} nm and is now "
                             f"{d1 - d0:.0f} nm further from it",
                  "rule": ">= 20 nm travelled in 3 h, >= 80% of it away from the destination, > 50 nm from it",
                  "destination_port": port, "from": start.evidence(), "to": end.evidence(),
                  "distance_to_port_nm": {"before": round(d0, 1), "after": round(d1, 1)}},
    )], []


# -- pairs ------------------------------------------------------------------------------------
def _sized(length: int | None) -> bool:
    return length is not None and length >= MIN_LENGTH_M


def detect_rendezvous(a_mmsi: int, b_mmsi: int, a_cls: str | None, b_cls: str | None, a: Sequence[Fix],
                      b: Sequence[Fix], start: datetime, end: datetime, place: PlaceLookup,
                      a_len: int | None = None, b_len: int | None = None) -> Result:
    """Ship-to-ship meeting: both sea-going (>= 50 m, known class), < 0.5 nm, both < 3 kn, >= 30 min,
    outside ports/anchorages."""
    if a_cls in STS_EXEMPT or b_cls in STS_EXEMPT:
        return [], []
    if a_cls is None or b_cls is None or not (_sized(a_len) and _sized(b_len)):
        return [], [Suppressed("rendezvous", "class or size unknown, or < 50 m (small craft raft up routinely)")]
    res = pair_analysis(a, b, start, end)
    findings: list[Finding] = []
    suppressed: list[Suppressed] = []
    for r in res["rendezvous"]:
        ev = r["evidence"]
        place_hit = place(ev["a"]["lat"], ev["a"]["lon"])
        if place_hit:
            suppressed.append(Suppressed("rendezvous", f"inside {place_hit['kind']} '{place_hit['name']}'"))
            continue
        t0 = datetime.fromisoformat(r["start"])
        for me, other in ((a_mmsi, b_mmsi), (b_mmsi, a_mmsi)):
            findings.append(Finding(
                mmsi=me, type="rendezvous", severity="medium", score=round(min(1.0, r["duration_min"] / 240), 3),
                window_start=t0, window_end=datetime.fromisoformat(r["end"]), lat=ev["a"]["lat"], lon=ev["a"]["lon"],
                method="rule.rendezvous.v1", dedupe_key=f"rendezvous:{me}:{other}:{t0.date().isoformat()}",
                evidence={"summary": f"Within {r['min_distance_nm']} nm of MMSI {other} at low speed for "
                                     f"{r['duration_min']:.0f} min outside port areas",
                          "rule": "distance < 0.5 nm, both SOG < 3 kn, >= 30 min, not in port/anchorage, "
                                  "both >= 50 m with known class",
                          "other_mmsi": other, **r, "params": res["params"]},
            ))
    return findings, suppressed


def detect_collision_risk(a_mmsi: int, b_mmsi: int, a: Fix, b: Fix, place: PlaceLookup,
                          cpa_nm: float = 0.25, tcpa_min: float = 15.0,
                          a_len: int | None = None, b_len: int | None = None) -> Result:
    if (a.sog or 0) < 3 or (b.sog or 0) < 3:
        return [], []
    if not (_sized(a_len) and _sized(b_len)):
        return [], [Suppressed("collision_risk", "size unknown or < 50 m (small craft pass close routinely)")]
    if abs((a.t - b.t).total_seconds()) > 120:
        return [], [Suppressed("collision_risk", "latest fixes more than 2 min apart (stale course)")]
    r = cpa_tcpa(a, b)
    if r is None or r["diverging"] or r["cpa_nm"] > cpa_nm or r["tcpa_min"] > tcpa_min:
        return [], []
    if place(a.lat, a.lon) and place(b.lat, b.lon):
        return [], [Suppressed("collision_risk", "both vessels inside a port/anchorage area")]
    sev = "high" if r["cpa_nm"] < 0.1 and r["tcpa_min"] < 6 else "medium"
    bucket = a.t.replace(minute=a.t.minute - a.t.minute % 30, second=0, microsecond=0).isoformat()
    lo, hi = sorted((a_mmsi, b_mmsi))
    out = []
    for me, other, fx in ((a_mmsi, b_mmsi, a), (b_mmsi, a_mmsi, b)):
        out.append(Finding(
            mmsi=me, type="collision_risk", severity=sev,
            score=round(max(0.0, 1 - r["cpa_nm"] / cpa_nm) * max(0.0, 1 - r["tcpa_min"] / (tcpa_min * 2)), 3),
            window_start=a.t, window_end=a.t + timedelta(minutes=max(0.0, r["tcpa_min"])), lat=fx.lat, lon=fx.lon,
            method="rule.cpa_tcpa.v1", dedupe_key=f"collision_risk:{lo}:{hi}:{me}:{bucket}",
            evidence={"summary": f"CPA {r['cpa_nm']} nm with MMSI {other} in {r['tcpa_min']} min on current courses",
                      "rule": f"CPA < {cpa_nm} nm and 0 < TCPA <= {tcpa_min} min, both SOG >= 3 kn, "
                              f"both >= {MIN_LENGTH_M} m, fixes <= 2 min apart, not both in port",
                      "other_mmsi": other, "cpa": r, "this_fix": fx.evidence(),
                      "other_fix": (b if fx is a else a).evidence()},
        ))
    return out, []


def run_vessel_detectors(ctx: VesselContext, gaps: Sequence[dict[str, Any]], baselines: BaselineSet,
                         gap_s: float, destination_port: dict[str, Any] | None = None) -> Result:
    findings: list[Finding] = []
    suppressed: list[Suppressed] = []
    for found, held in (
        detect_going_dark(ctx, gaps, baselines),
        detect_position_jumps(ctx),
        detect_speed(ctx, baselines),
        detect_sudden_speed_change(ctx),
        detect_course(ctx, baselines),
        detect_loiter(ctx, gap_s),
        detect_identity_change(ctx),
        detect_destination_inconsistency(ctx, destination_port),
    ):
        findings += found
        suppressed += held
    for item in findings:
        if not (item.evidence and item.method) or math.isnan(item.score):
            raise ValueError(f"detector produced an unexplained finding: {item.type}")
    return findings, suppressed
