"""Analytics on hand-built trajectories with known answers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from analytics.encounters import cpa_tcpa, pair_analysis, resample
from analytics.geo import destination, haversine_nm
from analytics.predict import PredictionUnavailable, predict
from analytics.trajectory import (
    Fix,
    analyze,
    detect_gaps,
    detect_loitering,
    detect_stops,
    douglas_peucker,
    downsample,
    gap_threshold_s,
)

T0 = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)


def straight(n: int, sog: float = 12.0, cog: float = 90.0, step_s: int = 60, lat: float = 50.0,
             lon: float = -1.0, t0: datetime = T0, nav: int | None = 0) -> list[Fix]:
    out = []
    for i in range(n):
        la, lo = destination(lat, lon, cog, sog * step_s * i / 3600)
        out.append(Fix(t=t0 + timedelta(seconds=step_s * i), lat=la, lon=lo, sog=sog, cog=cog, nav_status=nav))
    return out


def test_distance_and_speeds_on_straight_line() -> None:
    fixes = straight(61)  # one hour at 12 kn
    r = analyze(fixes, T0, T0 + timedelta(hours=1))
    assert r["distance_nm"] == pytest.approx(12.0, rel=0.01)
    assert r["avg_speed_knots"] == 12.0
    assert r["avg_speed_over_ground_track_knots"] == pytest.approx(12.0, rel=0.01)
    assert r["straightness_index"] == pytest.approx(1.0, abs=0.001)
    assert r["ais_gaps"] == [] and r["stops"] == []
    assert r["time_by_state_min"] == {"underway": 60.0}
    assert r["max_speed_evidence"]["sog"] == 12.0


def test_gap_detected_with_evidence_and_excluded_from_distance() -> None:
    a = straight(30)
    b = straight(30, t0=a[-1].t + timedelta(hours=2), lat=a[-1].lat, lon=a[-1].lon + 0.5)
    pts = a + b
    gaps = detect_gaps(pts, gap_threshold_s(pts))
    assert len(gaps) == 1
    g = gaps[0]
    assert g["duration_min"] == 120.0
    assert g["last_known"]["t"] == a[-1].t.isoformat() and g["resumed"]["t"] == b[0].t.isoformat()
    r = analyze(pts, T0, b[-1].t)
    assert r["time_by_state_min"]["unobserved"] == 120.0
    # distance only counts observed segments (~5.8 nm each half), not the 2 h jump
    assert r["distance_nm"] == pytest.approx(11.6, rel=0.02)


def test_gap_threshold_scales_with_reporting_rate() -> None:
    assert gap_threshold_s(straight(20, step_s=10)) == 600  # floor
    assert gap_threshold_s(straight(20, step_s=180)) == 1080  # 6 x median


def test_stop_detection_and_anchor_kind() -> None:
    moving = straight(10)
    anchored = [Fix(t=moving[-1].t + timedelta(minutes=i + 1), lat=moving[-1].lat, lon=moving[-1].lon,
                    sog=0.1, nav_status=1) for i in range(30)]
    stops = detect_stops(moving + anchored, gap_s=600)
    assert len(stops) == 1
    s = stops[0]
    assert s["kind"] == "at_anchor" and s["duration_min"] == 29.0 and s["fixes"] == 30
    short = detect_stops(moving + anchored[:5], gap_s=600)
    assert short == []


def test_loitering_detects_circling_but_not_anchored() -> None:
    circle = []
    for i in range(150):  # 2.5 h circling 0.5 nm radius at 3 kn
        la, lo = destination(50.0, -1.0, (i * 12) % 360, 0.5)
        circle.append(Fix(t=T0 + timedelta(minutes=i), lat=la, lon=lo, sog=3.0, cog=(i * 12 + 90) % 360, nav_status=0))
    events = detect_loitering(circle, gap_s=600)
    assert len(events) >= 1 and events[0]["max_radius_nm"] <= 0.6
    assert events[0]["evidence"]
    anchored = [Fix(t=f.t, lat=f.lat, lon=f.lon, sog=3.0, nav_status=1) for f in circle]
    assert detect_loitering(anchored, gap_s=600) == []
    assert detect_loitering(straight(150), gap_s=600) == []


def test_course_reversal_counted() -> None:
    out = straight(10, cog=90)
    back = straight(10, cog=270, t0=out[-1].t + timedelta(minutes=1), lat=out[-1].lat, lon=out[-1].lon)
    r = analyze(out + back, T0, back[-1].t)
    assert r["course_changes"]["reversals"] == 1
    assert r["straightness_index"] < 0.1


def test_empty_window() -> None:
    r = analyze([], T0, T0 + timedelta(hours=1))
    assert r["distance_nm"] == 0 and r["first_fix"] is None and r["data_completeness"]["fixes"] == 0


@settings(max_examples=50, deadline=None)
@given(st.lists(st.tuples(st.floats(-0.5, 0.5), st.floats(-0.5, 0.5)), min_size=2, max_size=200),
       st.floats(1, 2000))
def test_douglas_peucker_properties(offsets: list[tuple[float, float]], tol: float) -> None:
    pts = [Fix(t=T0 + timedelta(seconds=i), lat=50 + a, lon=b) for i, (a, b) in enumerate(offsets)]
    kept = douglas_peucker(pts, tol)
    assert kept[0] == 0 and kept[-1] == len(pts) - 1
    assert kept == sorted(set(kept))
    assert len(kept) <= len(pts)
    assert douglas_peucker(pts, 0.0) == list(range(len(pts)))


def test_douglas_peucker_drops_collinear_points() -> None:
    # A meridian is straight in the local projection (an eastward great circle bows ~30 m at 50N).
    assert douglas_peucker(straight(100, cog=0.0), 25.0) == [0, 99]


def test_downsample_bounds() -> None:
    idx = list(range(1000))
    out = downsample(idx, 50)
    assert len(out) <= 50 and out[0] == 0 and out[-1] == 999


def test_predict_constant_velocity() -> None:
    last = Fix(t=T0, lat=50.0, lon=-1.0, sog=10.0, cog=0.0)
    r = predict(last, 60, 15, now=T0)
    assert [p["minutes_ahead"] for p in r["points"]] == [15, 30, 45, 60]
    final = r["points"][-1]
    assert haversine_nm(50.0, -1.0, final["lat"], final["lon"]) == pytest.approx(10.0, rel=0.001)
    assert final["lat"] > 50.0 and final["lon"] == pytest.approx(-1.0, abs=1e-6)
    assert r["points"][0]["radius_nm"] < final["radius_nm"]
    assert r["cone"]["type"] == "Polygon"
    assert r["method"].startswith("dead_reckoning.constant_velocity")


def test_predict_refuses_stale_or_speedless() -> None:
    with pytest.raises(PredictionUnavailable, match="old"):
        predict(Fix(t=T0, lat=50, lon=-1, sog=10, cog=0), 60, now=T0 + timedelta(hours=1))
    with pytest.raises(PredictionUnavailable, match="speed"):
        predict(Fix(t=T0, lat=50, lon=-1, sog=None, cog=0), 60, now=T0)


def test_predict_constant_turn_used_with_rot() -> None:
    r = predict(Fix(t=T0, lat=50, lon=-1, sog=10, cog=0), 30, 5, rot_deg_min=3.0, now=T0)
    assert r["method"].startswith("dead_reckoning.constant_turn")


def test_cpa_head_on() -> None:
    a = Fix(t=T0, lat=50.0, lon=-1.0, sog=10, cog=90)
    b_lat, b_lon = destination(50.0, -1.0, 90, 10)  # 10 nm east, heading west
    b = Fix(t=T0, lat=b_lat, lon=b_lon, sog=10, cog=270)
    r = cpa_tcpa(a, b)
    assert r is not None
    assert r["cpa_nm"] == pytest.approx(0.0, abs=0.05)
    assert r["tcpa_min"] == pytest.approx(30.0, rel=0.02)
    assert not r["diverging"]


def test_cpa_needs_kinematics() -> None:
    assert cpa_tcpa(Fix(t=T0, lat=50, lon=-1), Fix(t=T0, lat=50, lon=-1, sog=1, cog=1)) is None


def test_rendezvous_and_encounter() -> None:
    a = [Fix(t=T0 + timedelta(minutes=i), lat=50.0, lon=-1.0, sog=0.5) for i in range(60)]
    b = [Fix(t=T0 + timedelta(minutes=i), lat=50.002, lon=-1.0, sog=0.4) for i in range(60)]  # 0.12 nm
    r = pair_analysis(a, b, T0, T0 + timedelta(minutes=59))
    assert r["closest_approach"]["distance_nm"] == pytest.approx(0.12, abs=0.01)
    assert len(r["encounters"]) == 1 and len(r["rendezvous"]) == 1
    assert r["rendezvous"][0]["duration_min"] >= 30
    fast = [Fix(t=f.t, lat=f.lat, lon=f.lon, sog=12) for f in b]
    assert pair_analysis(a, fast, T0, T0 + timedelta(minutes=59))["rendezvous"] == []


def test_resample_does_not_bridge_gaps() -> None:
    pts = [Fix(t=T0, lat=50, lon=-1, sog=5), Fix(t=T0 + timedelta(hours=3), lat=50.1, lon=-1, sog=5)]
    res = resample(pts, T0, T0 + timedelta(hours=3), 3600, max_interp_gap_s=600)
    assert res[0] is not None and res[1] is None and res[2] is None and res[3] is not None


def test_straightness_never_exceeds_one_across_gaps() -> None:
    """Regression: net displacement spanning a gap must not exceed the measured path."""
    a = straight(10)
    b = straight(10, t0=a[-1].t + timedelta(hours=2), lat=a[-1].lat, lon=a[-1].lon + 0.5)
    r = analyze(a + b, T0, b[-1].t)
    assert r["straightness_index"] is not None and 0.95 <= r["straightness_index"] <= 1.0
