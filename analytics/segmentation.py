"""Stop classification and voyage segmentation."""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from analytics.trajectory import Fix, _segments

METHOD = "aquatrace.segmentation.v1"
VOYAGE_SPLIT_GAP_S = 6 * 3600


def classify_stop(stop: dict[str, Any], port: dict[str, Any] | None,
                  anchorage: dict[str, Any] | None) -> tuple[str, str]:
    """Return (kind, basis): moored | at_anchor | stopped, and why."""
    nav = stop.get("nav_status")
    if nav == 5:
        return "moored", "navigational status 5 (moored)"
    if nav == 1:
        return "at_anchor", "navigational status 1 (at anchor)"
    if anchorage:
        return "at_anchor", f"inside anchorage zone '{anchorage['name']}'"
    if port:
        return "moored", f"stationary inside port area '{port['name']}' (no anchor status broadcast)"
    return "stopped", "stationary outside known port/anchorage areas"


def segment_voyages(points: Sequence[Fix], stops: Sequence[dict[str, Any]], gap_s: float,
                    window_start: datetime, window_end: datetime) -> list[dict[str, Any]]:
    """Voyages = movement between port calls. Also split on silences > 6 h.

    A voyage touching the window edge or a long gap is marked ``complete=False``.
    """
    pts = list(points)
    if len(pts) < 2:
        return []
    calls = [s for s in stops if s.get("port")]
    boundaries: list[tuple[datetime, datetime, str, dict[str, Any] | None]] = []
    for s in calls:
        boundaries.append((datetime.fromisoformat(s["start"]), datetime.fromisoformat(s["end"]), "port_call",
                           s["port"]))
    for a, b in zip(pts, pts[1:], strict=False):
        if (b.t - a.t).total_seconds() > VOYAGE_SPLIT_GAP_S:
            boundaries.append((a.t, b.t, "gap", None))
    boundaries.sort(key=lambda x: x[0])

    voyages = []
    cursor_t = pts[0].t
    start_by, origin = "window_start" if pts[0].t - window_start < (pts[1].t - pts[0].t) * 2 else "first_fix", None
    for b_start, b_end, kind, port in [*boundaries, (window_end, window_end, "window_end", None)]:
        seg = [p for p in pts if cursor_t <= p.t <= b_start]
        if len(seg) >= 2 and any((p.sog or 0) >= 1.0 for p in seg):
            segs = _segments(seg, gap_s)
            dist = sum(s[3] for s in segs)
            sogs = [p.sog for p in seg if p.sog is not None]
            if dist >= 1.0:
                voyages.append({
                    "start_time": seg[0].t, "end_time": seg[-1].t,
                    "origin_port": origin, "destination_port": port,
                    "distance_nm": round(dist, 2),
                    "duration_min": round((seg[-1].t - seg[0].t).total_seconds() / 60, 1),
                    "avg_sog_knots": round(statistics.fmean(sogs), 2) if sogs else None,
                    "max_sog_knots": max(sogs) if sogs else None,
                    "fixes": len(seg), "started_by": start_by, "ended_by": kind,
                    "complete": start_by == "port_call" and kind == "port_call",
                    "method": METHOD,
                })
        cursor_t = b_end
        start_by, origin = kind, port
    return voyages
