"""Baseline trajectory prediction: dead reckoning (constant velocity / constant turn).

The uncertainty radius is a heuristic (not yet calibrated against held-out data;
Phase 7 replaces it with a Kalman filter and reports ADE/FDE against this baseline).
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from analytics.geo import destination
from analytics.trajectory import Fix

METHOD_CV = "dead_reckoning.constant_velocity.v1"
METHOD_CT = "dead_reckoning.constant_turn.v1"
UNCERTAINTY = "radius_nm = 0.1 + 0.08 * distance_nm + 0.002 * minutes * sog (heuristic, uncalibrated)"


class PredictionUnavailable(Exception):
    pass


def radius_nm(dist_nm: float, minutes: float, sog: float) -> float:
    return 0.1 + 0.08 * dist_nm + 0.002 * minutes * sog


def predict(last: Fix, horizon_min: int, step_min: int = 5, rot_deg_min: float | None = None,
            now: datetime | None = None, max_fix_age_min: float = 30.0) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    age_min = (now - last.t).total_seconds() / 60
    if age_min > max_fix_age_min:
        raise PredictionUnavailable(f"latest fix is {age_min:.0f} min old (max {max_fix_age_min:.0f})")
    if last.sog is None:
        raise PredictionUnavailable("latest fix has no speed over ground")
    if last.sog >= 0.5 and last.cog is None and last.heading is None:
        raise PredictionUnavailable("latest fix has neither course nor heading")

    use_turn = rot_deg_min is not None and 0.5 <= abs(rot_deg_min) <= 30 and last.sog >= 2
    course = last.cog if last.cog is not None else (last.heading or 0.0)
    lat, lon = last.lat, last.lon
    points: list[dict[str, Any]] = []
    total_min = horizon_min + age_min  # predict from the fix time, not from now
    t_min = 0.0
    dist = 0.0
    next_out = age_min + step_min if age_min > 0 else step_min
    while t_min < total_min - 1e-9:
        dt = min(1.0, total_min - t_min)
        if last.sog >= 0.5:
            step_nm = last.sog * dt / 60
            lat, lon = destination(lat, lon, course, step_nm)
            dist += step_nm
            if use_turn:
                assert rot_deg_min is not None
                course = (course + rot_deg_min * dt) % 360
        t_min += dt
        if t_min + 1e-9 >= next_out or t_min >= total_min - 1e-9:
            points.append({
                "t": (last.t + timedelta(minutes=t_min)).isoformat(),
                "minutes_ahead": round(t_min - age_min, 1),
                "lat": round(lat, 6), "lon": round(lon, 6),
                "radius_nm": round(radius_nm(dist, t_min, last.sog), 3),
            })
            next_out += step_min
    return {
        "method": METHOD_CT if use_turn else METHOD_CV,
        "uncertainty_model": UNCERTAINTY,
        "from_fix": last.evidence(),
        "fix_age_min": round(age_min, 1),
        "assumptions": {"sog_knots": last.sog, "course_deg": last.cog if last.cog is not None else last.heading,
                        "rot_deg_min": rot_deg_min if use_turn else None},
        "points": points,
        "cone": cone(points, last),
    }


def cone(points: list[dict[str, Any]], origin: Fix) -> dict[str, Any] | None:
    """GeoJSON Polygon around the predicted path, width = 2 x radius at each point."""
    if not points:
        return None
    left: list[list[float]] = []
    right: list[list[float]] = []
    prev = (origin.lat, origin.lon)
    for p in points:
        bearing = math.degrees(math.atan2(
            (p["lon"] - prev[1]) * math.cos(math.radians(p["lat"])), p["lat"] - prev[0])) % 360
        if prev == (p["lat"], p["lon"]):
            bearing = 0.0
        for side, out in ((-90, left), (90, right)):
            la, lo = destination(p["lat"], p["lon"], (bearing + side) % 360, p["radius_nm"])
            out.append([round(lo, 6), round(la, 6)])
        prev = (p["lat"], p["lon"])
    ring = [[origin.lon, origin.lat], *left, *reversed(right), [origin.lon, origin.lat]]
    return {"type": "Polygon", "coordinates": [ring]}
