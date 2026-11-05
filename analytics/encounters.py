"""Multi-vessel analytics: common time axis, CPA/TCPA, encounters, rendezvous."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from analytics.geo import haversine_nm, to_local_nm, velocity_nm_h
from analytics.trajectory import Fix, clean, gap_threshold_s

METHOD = "aquatrace.encounters.v1"


def resample(points: Sequence[Fix], start: datetime, end: datetime, step_s: int,
             max_interp_gap_s: float | None = None) -> list[Fix | None]:
    """Linear interpolation onto a fixed axis. ``None`` where not observed (gaps, outside span)."""
    pts = clean(points)
    gap = max_interp_gap_s if max_interp_gap_s is not None else gap_threshold_s(pts)
    out: list[Fix | None] = []
    j = 0
    t = start
    while t <= end:
        while j + 1 < len(pts) and pts[j + 1].t <= t:
            j += 1
        a = pts[j] if pts and pts[j].t <= t else None
        b = pts[j + 1] if a is not None and j + 1 < len(pts) else None
        if a is None:
            out.append(None)
        elif a.t == t:
            out.append(a)
        elif b is None or (b.t - a.t).total_seconds() > gap:
            out.append(None)
        else:
            f = (t - a.t).total_seconds() / (b.t - a.t).total_seconds()
            dlon = (b.lon - a.lon + 540) % 360 - 180
            sog = a.sog if b.sog is None or a.sog is None else a.sog + f * (b.sog - a.sog)
            out.append(Fix(t=t, lat=a.lat + f * (b.lat - a.lat), lon=a.lon + f * dlon, sog=sog,
                           cog=a.cog, nav_status=a.nav_status))
        t += timedelta(seconds=step_s)
    return out


def cpa_tcpa(a: Fix, b: Fix) -> dict[str, Any] | None:
    """Closest point of approach assuming both hold current SOG/COG (flat-earth, local)."""
    if None in (a.sog, a.cog, b.sog, b.cog):
        return None
    assert a.sog is not None and a.cog is not None and b.sog is not None and b.cog is not None
    # Bring b to a's timestamp by dead reckoning in local coordinates.
    lat0, lon0 = a.lat, a.lon
    bx, by = to_local_nm(b.lat, b.lon, lat0, lon0)
    vax, vay = velocity_nm_h(a.sog, a.cog)
    vbx, vby = velocity_nm_h(b.sog, b.cog)
    dt_h = (a.t - b.t).total_seconds() / 3600
    bx, by = bx + vbx * dt_h, by + vby * dt_h
    rx, ry = bx, by
    vx, vy = vbx - vax, vby - vay
    v2 = vx * vx + vy * vy
    tcpa_h = 0.0 if v2 < 1e-9 else -(rx * vx + ry * vy) / v2
    cx, cy = rx + vx * tcpa_h, ry + vy * tcpa_h
    return {
        "reference_time": a.t.isoformat(),
        "current_distance_nm": round(math.hypot(rx, ry), 3),
        "cpa_nm": round(math.hypot(cx, cy), 3),
        "tcpa_min": round(tcpa_h * 60, 1),
        "diverging": tcpa_h < 0,
        "method": "linear CPA/TCPA from latest SOG/COG, local equirectangular frame",
    }


def pair_analysis(a: Sequence[Fix], b: Sequence[Fix], start: datetime, end: datetime, step_s: int = 60,
                  encounter_nm: float = 1.0, rendezvous_nm: float = 0.5, rendezvous_sog: float = 3.0,
                  rendezvous_min_s: float = 1800.0) -> dict[str, Any]:
    ra, rb = resample(a, start, end, step_s), resample(b, start, end, step_s)
    dists: list[tuple[datetime, float, Fix, Fix]] = []
    for fa, fb in zip(ra, rb, strict=True):
        if fa is not None and fb is not None:
            dists.append((fa.t, haversine_nm(fa.lat, fa.lon, fb.lat, fb.lon), fa, fb))

    closest = min(dists, key=lambda d: d[1], default=None)
    encounters = _runs(dists, lambda d: d[1] <= encounter_nm, step_s)
    rendezvous = [
        r for r in _runs(dists, lambda d: d[1] <= rendezvous_nm and (d[2].sog or 99) < rendezvous_sog
                         and (d[3].sog or 99) < rendezvous_sog, step_s)
        if r["duration_min"] * 60 >= rendezvous_min_s
    ]
    return {
        "method": METHOD,
        "params": {"step_s": step_s, "encounter_nm": encounter_nm, "rendezvous_nm": rendezvous_nm,
                   "rendezvous_max_sog_knots": rendezvous_sog, "rendezvous_min_s": rendezvous_min_s},
        "overlap_samples": len(dists),
        "closest_approach": None if closest is None else {
            "t": closest[0].isoformat(), "distance_nm": round(closest[1], 3),
            "a": closest[2].evidence(), "b": closest[3].evidence(),
        },
        "encounters": encounters,
        "rendezvous": rendezvous,
    }


def _runs(dists: list[tuple[datetime, float, Fix, Fix]], pred: Any, step_s: int) -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    cur: list[tuple[datetime, float, Fix, Fix]] = []

    def close() -> None:
        if cur:
            m = min(cur, key=lambda d: d[1])
            runs.append({
                "start": cur[0][0].isoformat(), "end": cur[-1][0].isoformat(),
                "duration_min": round(((cur[-1][0] - cur[0][0]).total_seconds() + step_s) / 60, 1),
                "min_distance_nm": round(m[1], 3),
                "evidence": {"t": m[0].isoformat(), "a": m[2].evidence(), "b": m[3].evidence()},
            })

    prev_t: datetime | None = None
    for d in dists:
        contiguous = prev_t is not None and (d[0] - prev_t).total_seconds() <= step_s
        if pred(d):
            if cur and not contiguous:
                close()
                cur = []
            cur.append(d)
        elif cur:
            close()
            cur = []
        prev_t = d[0]
    close()
    return runs
