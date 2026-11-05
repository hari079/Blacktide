"""Trajectory cleaning: de-duplication, spike removal, stationary-jitter smoothing, fixed-step resampling.

Cleaning never invents positions: spikes are *removed* (and reported), jitter smoothing only
replaces a stationary fix by the median of its stationary neighbours, and resampling marks
unobserved steps as ``None`` instead of bridging gaps.
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from analytics.encounters import resample
from analytics.geo import haversine_nm
from analytics.trajectory import Fix, clean


def implied_knots(a: Fix, b: Fix) -> float:
    dt_h = max((b.t - a.t).total_seconds(), 1.0) / 3600
    return haversine_nm(a.lat, a.lon, b.lat, b.lon) / dt_h


def remove_spikes(points: Sequence[Fix], max_knots: float = 60.0) -> tuple[list[Fix], list[dict[str, Any]]]:
    """Drop isolated outliers: fix B is a spike if A->B and B->C are both implausible but A->C is not."""
    pts = clean(points)
    if len(pts) < 3:
        return pts, []
    kept = [pts[0]]
    dropped: list[dict[str, Any]] = []
    for i in range(1, len(pts) - 1):
        a, b, c = kept[-1], pts[i], pts[i + 1]
        if implied_knots(a, b) > max_knots and implied_knots(b, c) > max_knots and implied_knots(a, c) <= max_knots:
            dropped.append({**b.evidence(), "reason": "spike", "implied_knots_in": round(implied_knots(a, b), 1),
                            "implied_knots_out": round(implied_knots(b, c), 1)})
            continue
        kept.append(b)
    kept.append(pts[-1])
    return kept, dropped


def smooth_stationary(points: Sequence[Fix], sog_max: float = 0.5, window: int = 5) -> list[Fix]:
    """Median-filter lat/lon inside runs of stationary fixes (anchor/berth GPS jitter)."""
    pts = list(points)
    half = window // 2
    out = []
    for i, p in enumerate(pts):
        if p.sog is None or p.sog >= sog_max:
            out.append(p)
            continue
        lo, hi = i, i
        while lo > 0 and i - lo < half and pts[lo - 1].sog is not None and (pts[lo - 1].sog or 0) < sog_max:
            lo -= 1
        while hi < len(pts) - 1 and hi - i < half and pts[hi + 1].sog is not None and (pts[hi + 1].sog or 0) < sog_max:
            hi += 1
        run = pts[lo:hi + 1]
        if len(run) < 3:
            out.append(p)
            continue
        out.append(replace(p, lat=statistics.median(x.lat for x in run), lon=statistics.median(x.lon for x in run)))
    return out


def resample_fixed(points: Sequence[Fix], step_s: int, start: datetime | None = None,
                   end: datetime | None = None, max_gap_s: float | None = None) -> list[Fix | None]:
    """Fixed-interval series for ML. ``None`` where the vessel was not observed."""
    pts = clean(points)
    if not pts:
        return []
    s = start or pts[0].t
    e = end or pts[-1].t
    return resample(pts, s, e, step_s, max_interp_gap_s=max_gap_s)


def clean_trajectory(points: Sequence[Fix], max_knots: float = 60.0) -> tuple[list[Fix], dict[str, Any]]:
    """Full cleaning pipeline; the report says exactly what changed."""
    raw = list(points)
    deduped = clean(raw)
    despiked, spikes = remove_spikes(deduped, max_knots)
    smoothed = smooth_stationary(despiked)
    moved = sum(1 for a, b in zip(despiked, smoothed, strict=True) if (a.lat, a.lon) != (b.lat, b.lon))
    return smoothed, {"input": len(raw), "duplicates_removed": len(raw) - len(deduped),
                      "spikes_removed": spikes, "stationary_fixes_smoothed": moved,
                      "method": "dedupe(t) -> spike removal (A-B-C implied speed) -> median filter on stationary runs"}
