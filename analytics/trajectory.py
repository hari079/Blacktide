"""Deterministic per-vessel trajectory analytics. Every output carries its evidence.

All functions are pure: they take a time-ordered list of ``Fix`` and return values
plus the rows that support them. Thresholds are explicit parameters and echoed in
the output under ``params`` so a response can state exactly how it was computed.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from analytics.geo import angle_diff, haversine_nm, to_local_nm

METHOD = "aquatrace.trajectory.v1"

NAV_STATE = {0: "underway", 8: "underway", 1: "at_anchor", 5: "moored", 7: "fishing"}
SPEED_BINS = [0.0, 0.5, 3.0, 6.0, 10.0, 14.0, 18.0, 22.0, 30.0]


@dataclass(frozen=True, slots=True)
class Fix:
    t: datetime
    lat: float
    lon: float
    sog: float | None = None
    cog: float | None = None
    heading: float | None = None
    nav_status: int | None = None
    suspect_jump: bool = False

    def evidence(self) -> dict[str, Any]:
        return {"t": self.t.isoformat(), "lat": round(self.lat, 6), "lon": round(self.lon, 6),
                "sog": self.sog, "cog": self.cog, "nav_status": self.nav_status}


def clean(points: Sequence[Fix]) -> list[Fix]:
    """Sort by time and drop exact-time duplicates (first wins)."""
    out: list[Fix] = []
    for p in sorted(points, key=lambda f: f.t):
        if out and out[-1].t == p.t:
            continue
        out.append(p)
    return out


def intervals_s(points: Sequence[Fix]) -> list[float]:
    return [(b.t - a.t).total_seconds() for a, b in zip(points, points[1:], strict=False)]


def gap_threshold_s(points: Sequence[Fix], floor_s: float = 600.0, factor: float = 6.0) -> float:
    """Silence longer than max(floor, factor x median reporting interval) counts as a gap."""
    iv = [x for x in intervals_s(points) if x > 0]
    return max(floor_s, factor * statistics.median(iv)) if iv else floor_s


# -- simplification -----------------------------------------------------------
def douglas_peucker(points: Sequence[Fix], tolerance_m: float) -> list[int]:
    """Indices of points kept by Douglas-Peucker (iterative). First/last always kept."""
    n = len(points)
    if n <= 2 or tolerance_m <= 0:
        return list(range(n))
    lat0, lon0 = points[0].lat, points[0].lon
    xy = [to_local_nm(p.lat, p.lon, lat0, lon0) for p in points]
    tol_nm = tolerance_m / 1852.0
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        (x1, y1), (x2, y2) = xy[i], xy[j]
        dx, dy = x2 - x1, y2 - y1
        seg = math.hypot(dx, dy)
        best, best_k = -1.0, -1
        for k in range(i + 1, j):
            px, py = xy[k]
            d = (abs(dy * px - dx * py + x2 * y1 - y2 * x1) / seg) if seg > 0 else math.hypot(px - x1, py - y1)
            if d > best:
                best, best_k = d, k
        if best > tol_nm and best_k > 0:
            keep[best_k] = True
            stack.append((i, best_k))
            stack.append((best_k, j))
    return [i for i, k in enumerate(keep) if k]


def downsample(indices: list[int], max_points: int) -> list[int]:
    if len(indices) <= max_points or max_points < 2:
        return indices
    step = (len(indices) - 1) / (max_points - 1)
    picked = sorted({indices[round(i * step)] for i in range(max_points)})
    return picked


# -- metrics ------------------------------------------------------------------
def _segments(points: Sequence[Fix], gap_s: float) -> list[tuple[Fix, Fix, float, float]]:
    """(a, b, dt_s, dist_nm) for consecutive fixes that are not gaps or jumps."""
    segs = []
    for a, b in zip(points, points[1:], strict=False):
        dt = (b.t - a.t).total_seconds()
        if dt <= 0 or dt > gap_s or b.suspect_jump:
            continue
        segs.append((a, b, dt, haversine_nm(a.lat, a.lon, b.lat, b.lon)))
    return segs


def detect_gaps(points: Sequence[Fix], threshold_s: float) -> list[dict[str, Any]]:
    gaps = []
    for a, b in zip(points, points[1:], strict=False):
        dt = (b.t - a.t).total_seconds()
        if dt > threshold_s:
            dist = haversine_nm(a.lat, a.lon, b.lat, b.lon)
            gaps.append({
                "start": a.t.isoformat(), "end": b.t.isoformat(), "duration_min": round(dt / 60, 1),
                "last_known": a.evidence(), "resumed": b.evidence(),
                "distance_nm": round(dist, 2), "implied_speed_knots": round(dist / (dt / 3600), 1),
            })
    return gaps


def detect_stops(points: Sequence[Fix], gap_s: float, sog_max: float = 0.5,
                 min_duration_s: float = 900.0) -> list[dict[str, Any]]:
    """Contiguous runs with reported SOG < ``sog_max`` lasting >= ``min_duration_s``."""
    stops: list[dict[str, Any]] = []
    run: list[Fix] = []

    def close() -> None:
        if len(run) >= 2 and (run[-1].t - run[0].t).total_seconds() >= min_duration_s:
            navs = [p.nav_status for p in run if p.nav_status is not None]
            nav = max(set(navs), key=navs.count) if navs else None
            stops.append({
                "start": run[0].t.isoformat(), "end": run[-1].t.isoformat(),
                "duration_min": round((run[-1].t - run[0].t).total_seconds() / 60, 1),
                "lat": round(statistics.fmean(p.lat for p in run), 6),
                "lon": round(statistics.fmean(p.lon for p in run), 6),
                "kind": NAV_STATE.get(nav, "stopped") if nav in (1, 5) else "stopped",
                "nav_status": nav, "fixes": len(run),
                "evidence": [run[0].evidence(), run[-1].evidence()],
            })

    prev: Fix | None = None
    for p in points:
        slow = p.sog is not None and p.sog < sog_max
        contiguous = prev is not None and (p.t - prev.t).total_seconds() <= gap_s
        if slow and (not run or contiguous):
            run.append(p)
        else:
            close()
            run = [p] if slow else []
        prev = p
    close()
    return stops


def detect_loitering(points: Sequence[Fix], gap_s: float, window_s: float = 7200.0,
                     max_radius_nm: float = 1.0, min_mean_sog: float = 1.0) -> list[dict[str, Any]]:
    """Moving (mean SOG >= min) but staying within ``max_radius_nm`` for >= ``window_s``.

    Excludes vessels reporting at anchor / moored / fishing, which explain the pattern.
    """
    events: list[dict[str, Any]] = []
    i = 0
    n = len(points)
    while i < n:
        j = i
        while j + 1 < n and (points[j + 1].t - points[i].t).total_seconds() <= window_s \
                and (points[j + 1].t - points[j].t).total_seconds() <= gap_s:
            j += 1
        span = points[i:j + 1]
        dur = (span[-1].t - span[0].t).total_seconds()
        if dur >= window_s * 0.9 and len(span) >= 10:
            clat = statistics.fmean(p.lat for p in span)
            clon = statistics.fmean(p.lon for p in span)
            radius = max(haversine_nm(clat, clon, p.lat, p.lon) for p in span)
            sogs = [p.sog for p in span if p.sog is not None]
            navs = {p.nav_status for p in span}
            if radius <= max_radius_nm and sogs and statistics.fmean(sogs) >= min_mean_sog \
                    and not navs & {1, 5, 7}:
                events.append({
                    "start": span[0].t.isoformat(), "end": span[-1].t.isoformat(),
                    "duration_min": round(dur / 60, 1), "center": {"lat": round(clat, 6), "lon": round(clon, 6)},
                    "max_radius_nm": round(radius, 2), "mean_sog_knots": round(statistics.fmean(sogs), 1),
                    "evidence": [span[0].evidence(), span[len(span) // 2].evidence(), span[-1].evidence()],
                })
                i = j + 1
                continue
        i += 1
    return events


def course_change_stats(points: Sequence[Fix], gap_s: float, min_sog: float = 3.0,
                        sharp_deg: float = 30.0) -> dict[str, Any]:
    turns = []
    sharp: list[dict[str, Any]] = []
    for a, b in zip(points, points[1:], strict=False):
        if a.cog is None or b.cog is None or (a.sog or 0) < min_sog or (b.sog or 0) < min_sog:
            continue
        dt = (b.t - a.t).total_seconds()
        if dt <= 0 or dt > gap_s:
            continue
        d = angle_diff(a.cog, b.cog)
        turns.append(abs(d) / (dt / 60))
        if abs(d) >= sharp_deg:
            sharp.append({"from": a.evidence(), "to": b.evidence(), "change_deg": round(d, 1)})
    reversals = [s for s in sharp if abs(s["change_deg"]) >= 150]
    return {
        "samples": len(turns),
        "mean_turn_rate_deg_min": round(statistics.fmean(turns), 2) if turns else None,
        "sharp_changes": len(sharp), "reversals": len(reversals),
        "examples": sharp[:10],
    }


def time_by_state(points: Sequence[Fix], gap_s: float) -> dict[str, float]:
    """Minutes attributed to underway / at_anchor / moored / fishing / stopped / unknown.

    Each interval is attributed to the state of its first fix; gap intervals go to
    ``unobserved``.
    """
    out: dict[str, float] = {}
    for a, b in zip(points, points[1:], strict=False):
        dt = (b.t - a.t).total_seconds()
        if dt <= 0:
            continue
        if dt > gap_s:
            state = "unobserved"
        elif a.nav_status in NAV_STATE:
            state = NAV_STATE[a.nav_status]
        elif a.sog is not None:
            state = "underway" if a.sog >= 0.5 else "stopped"
        else:
            state = "unknown"
        out[state] = out.get(state, 0.0) + dt / 60
    return {k: round(v, 1) for k, v in sorted(out.items())}


def speed_histogram(points: Sequence[Fix]) -> list[dict[str, Any]]:
    sogs = [p.sog for p in points if p.sog is not None]
    hist = []
    for lo, hi in zip(SPEED_BINS, SPEED_BINS[1:] + [math.inf], strict=True):
        hist.append({"min_knots": lo, "max_knots": None if hi == math.inf else hi,
                     "count": sum(1 for s in sogs if lo <= s < hi)})
    return hist


def completeness(points: Sequence[Fix], window_s: float, gap_s: float) -> dict[str, Any]:
    n = len(points)
    iv = [x for x in intervals_s(points) if x > 0]
    observed = sum(min(x, gap_s) for x in iv)

    def field(attr: str) -> float:
        return round(sum(1 for p in points if getattr(p, attr) is not None) / n, 3) if n else 0.0

    cov = observed / window_s if window_s else 0.0
    score = round(0.6 * min(1.0, cov) + 0.4 * statistics.fmean([field("sog"), field("cog"), field("heading")]), 3) \
        if n else 0.0
    return {
        "fixes": n, "median_interval_s": round(statistics.median(iv), 1) if iv else None,
        "p90_interval_s": round(sorted(iv)[int(len(iv) * 0.9)], 1) if iv else None,
        "observed_fraction": round(min(1.0, cov), 3),
        "sog_present": field("sog"), "cog_present": field("cog"), "heading_present": field("heading"),
        "suspect_jumps": sum(1 for p in points if p.suspect_jump),
        "score": score,
        "score_method": "0.6*observed_fraction + 0.4*mean(field presence for sog,cog,heading)",
    }


def analyze(points: Sequence[Fix], window_start: datetime, window_end: datetime,
            stop_min_s: float = 900.0) -> dict[str, Any]:
    pts = clean(points)
    window_s = (window_end - window_start).total_seconds()
    gap_s = gap_threshold_s(pts)
    segs = _segments(pts, gap_s)
    distance = sum(s[3] for s in segs)
    path_time = sum(s[2] for s in segs)
    sogs = [p.sog for p in pts if p.sog is not None]
    max_fix = max((p for p in pts if p.sog is not None), key=lambda p: p.sog or 0, default=None)
    net = haversine_nm(pts[0].lat, pts[0].lon, pts[-1].lat, pts[-1].lon) if len(pts) >= 2 else 0.0
    # Straightness uses the observed path plus straight chords across gaps (a lower bound of the
    # true path), so it is always <= 1; jumps are excluded from both sides.
    gaps = detect_gaps(pts, gap_s)
    path_with_gaps = distance + sum(g["distance_nm"] for g in gaps)
    return {
        "method": METHOD,
        "params": {"gap_threshold_s": round(gap_s), "stop_sog_max_knots": 0.5, "stop_min_s": stop_min_s,
                   "loiter_window_s": 7200, "loiter_radius_nm": 1.0, "sharp_turn_deg": 30},
        "first_fix": pts[0].evidence() if pts else None,
        "last_fix": pts[-1].evidence() if pts else None,
        "distance_nm": round(distance, 2),
        "distance_method": "sum of great-circle segments; gaps and suspect jumps excluded",
        "avg_speed_knots": round(statistics.fmean(sogs), 2) if sogs else None,
        "avg_speed_over_ground_track_knots": round(distance / (path_time / 3600), 2) if path_time else None,
        "max_speed_knots": max_fix.sog if max_fix else None,
        "max_speed_evidence": max_fix.evidence() if max_fix else None,
        "speed_histogram": speed_histogram(pts),
        "time_by_state_min": time_by_state(pts, gap_s),
        "stops": detect_stops(pts, gap_s, min_duration_s=stop_min_s),
        "ais_gaps": gaps,
        "course_changes": course_change_stats(pts, gap_s),
        "straightness_index": round(min(1.0, net / path_with_gaps), 3) if path_with_gaps > 0.05 else None,
        "net_displacement_nm": round(net, 2),
        "loitering": detect_loitering(pts, gap_s),
        "data_completeness": completeness(pts, window_s, gap_s),
    }
