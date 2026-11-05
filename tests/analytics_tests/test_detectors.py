"""Detectors, cleaning, segmentation and baseline refusal on hand-built trajectories."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from analytics import detectors as det
from analytics.baselines import BaselineSet
from analytics.cleaning import clean_trajectory, remove_spikes, resample_fixed, smooth_stationary
from analytics.geo import destination
from analytics.segmentation import classify_stop, segment_voyages
from analytics.trajectory import Fix

T0 = datetime(2026, 11, 4, 12, 0, tzinfo=UTC)
NOW = T0.isoformat()


def line(n: int, sog: float = 12.0, cog: float = 90.0, step_s: int = 60, lat: float = 50.0, lon: float = -1.0,
         t0: datetime = T0) -> list[Fix]:
    out = []
    for i in range(n):
        la, lo = destination(lat, lon, cog, sog * step_s * i / 3600)
        out.append(Fix(t=t0 + timedelta(seconds=step_s * i), lat=la, lon=lo, sog=sog, cog=cog, nav_status=0))
    return out


def base_row(metric: str, cls: str, area: str = "all", n: int = 1000, vessels: int = 50,
             **pct: float) -> dict[str, Any]:
    return {"metric": metric, "vessel_class": cls, "area": area, "n": n, "vessels": vessels,
            "p50": pct.get("p50"), "p90": pct.get("p90"), "p95": pct.get("p95"), "p99": pct.get("p99"),
            "p999": pct.get("p999"), "computed_at": NOW}


BASES = BaselineSet([
    base_row("report_interval_s", "cargo", p99=600),
    base_row("sog_underway_knots", "cargo", p99=16, p999=18),
    base_row("sharp_turns_per_hour", "cargo", n=200, p99=2),
    base_row("sog_underway_knots", "tanker", n=40, vessels=3, p99=14, p999=15),  # too small
])


def ctx(fixes: list[Fix], cls: str | None = "cargo", **kw: Any) -> det.VesselContext:
    return det.VesselContext(mmsi=232000001, vessel_class=cls, area="english_channel", fixes=fixes, **kw)


# -- baselines ---------------------------------------------------------------------------------
def test_baseline_fallback_and_refusal() -> None:
    ref, why = BASES.get("sog_underway_knots", "cargo", "english_channel")
    assert ref and ref.area == "all" and why == "ok"  # falls back to (class, all)
    ref, why = BASES.get("sog_underway_knots", "tanker", "english_channel")
    assert ref is None and "insufficient sample" in why and "n=40" in why
    ref, why = BASES.get("sog_underway_knots", "fishing", None)
    assert ref is None and "no sog_underway_knots baseline" in why  # never borrows another class


# -- going dark -------------------------------------------------------------------------------
def gap(minutes: float, **kw: Any) -> dict[str, Any]:
    end = T0 + timedelta(minutes=minutes)
    g = {"start": T0.isoformat(), "end": end.isoformat(), "duration_min": minutes,
         "last_known": {"t": T0.isoformat(), "lat": 50.0, "lon": -1.0}, "resumed": {"t": end.isoformat(),
         "lat": 50.1, "lon": -1.0}, "distance_nm": 6.0, "implied_speed_knots": 6.0 / (minutes / 60),
         "coverage_vessels": 12, "near_boundary": False}
    g.update(kw)
    return g


def test_going_dark_flags_with_evidence() -> None:
    f, s = det.detect_going_dark(ctx([]), [gap(180)], BASES)
    assert len(f) == 1 and not s
    a = f[0]
    assert a.type == "ais_gap" and a.severity == "medium"  # 3 h: >= 2 h, < 6 h
    assert a.evidence["threshold_s"] == 1800 and a.evidence["baseline"]["n"] == 1000
    assert a.evidence["coverage_vessels_nearby"] == 12 and a.evidence["last_known"]["lat"] == 50.0


@pytest.mark.parametrize(("kw", "reason"), [
    ({"ingestion_outage_min": 30.0}, "AquaTrace ingestion outage"),
    ({"near_boundary": True}, "edge of the coverage area"),
    ({"coverage_vessels": 0}, "coverage outage"),
])
def test_going_dark_suppressed_for_coverage_reasons(kw: dict[str, Any], reason: str) -> None:
    f, s = det.detect_going_dark(ctx([]), [gap(600, **kw)], BASES)
    assert f == [] and reason in s[0].reason


def test_going_dark_refuses_without_baseline_and_ignores_short() -> None:
    f, s = det.detect_going_dark(ctx([], cls="fishing"), [gap(600)], BASES)
    assert f == [] and "no report_interval_s baseline" in s[0].reason
    assert det.detect_going_dark(ctx([]), [gap(20)], BASES) == ([], [])


# -- jumps --------------------------------------------------------------------------------------
def test_single_position_jump() -> None:
    pts = line(5)
    pts[3] = Fix(t=pts[3].t, lat=51.0, lon=-1.0, sog=12, cog=90, suspect_jump=True)
    f, _ = det.detect_position_jumps(ctx(pts))
    assert len(f) == 1 and f[0].type == "position_jump" and f[0].evidence["implied_speed_knots"] > 1000


def test_alternating_jumps_mean_mmsi_collision() -> None:
    pts = []
    for i in range(10):
        far = i % 2 == 1
        pts.append(Fix(t=T0 + timedelta(minutes=i), lat=52.0 if far else 50.0, lon=-1.0, sog=10,
                       suspect_jump=i > 0))
    f, _ = det.detect_position_jumps(ctx(pts))
    assert [x.type for x in f] == ["mmsi_collision"] and len(f[0].evidence["jumps"]) == 9


# -- speed ----------------------------------------------------------------------------------------
def test_class_speed_cap_needs_no_baseline() -> None:
    pts = line(10, sog=12)
    pts[4] = Fix(t=pts[4].t, lat=pts[4].lat, lon=pts[4].lon, sog=45.0)
    f, _ = det.detect_speed(ctx(pts, cls="tanker"), BASES)
    assert [x.type for x in f] == ["speed_implausible"] and f[0].evidence["peak"]["sog"] == 45.0


def test_speed_unusual_uses_baseline_and_needs_duration() -> None:
    fast = line(6, sog=28.0)  # 5 min > max(1.25*18, 1.5*16)=24
    f, s = det.detect_speed(ctx(fast), BASES)
    assert [x.type for x in f] == ["speed_unusual_for_class"] and f[0].evidence["limit_knots"] == 24.0
    blip = line(10, sog=12)
    blip[5] = Fix(t=blip[5].t, lat=blip[5].lat, lon=blip[5].lon, sog=28.0)
    assert det.detect_speed(ctx(blip), BASES)[0] == []
    f, s = det.detect_speed(ctx(fast, cls="tanker"), BASES)
    assert f == [] and "insufficient sample" in s[0].reason


def test_sudden_speed_change_large_hulls_only() -> None:
    pts = [Fix(t=T0, lat=50, lon=-1, sog=2.0), Fix(t=T0 + timedelta(seconds=30), lat=50.001, lon=-1, sog=16.0)]
    assert det.detect_sudden_speed_change(ctx(pts))[0][0].type == "sudden_speed_change"
    assert det.detect_sudden_speed_change(ctx(pts, cls="passenger"))[0] == []


# -- course ----------------------------------------------------------------------------------------
def test_course_reversal_cargo_only() -> None:
    out = line(5, cog=90)
    back = line(5, cog=270, t0=out[-1].t + timedelta(minutes=1), lat=out[-1].lat, lon=out[-1].lon)
    assert [x.type for x in det.detect_course(ctx(out + back), BASES)[0]] == ["course_reversal"]
    assert det.detect_course(ctx(out + back, cls="passenger"), BASES)[0] == []  # ferries shuttle


def test_zigzag_against_baseline() -> None:
    pts = []
    for i in range(12):
        pts.append(Fix(t=T0 + timedelta(minutes=2 * i), lat=50 + i * 0.002, lon=-1.0, sog=10,
                       cog=40.0 if i % 2 else 100.0))
    f, s = det.detect_course(ctx(pts), BASES)
    zig = [x for x in f if x.type == "zigzag"]
    assert zig and zig[0].evidence["baseline"]["p99"] == 2
    f, s = det.detect_course(ctx(pts, cls="tanker"), BASES)
    assert not [x for x in f if x.type == "zigzag"] and "no sharp_turns_per_hour baseline" in s[0].reason


# -- loitering -------------------------------------------------------------------------------------
def circling(cls: str | None = "cargo") -> list[Fix]:
    pts = []
    for i in range(150):
        la, lo = destination(50.0, -1.0, (i * 12) % 360, 0.5)
        pts.append(Fix(t=T0 + timedelta(minutes=i), lat=la, lon=lo, sog=3.0, cog=(i * 12 + 90) % 360, nav_status=0))
    return pts


def test_loitering_outside_and_inside_places() -> None:
    f, _ = det.detect_loiter(ctx(circling()), gap_s=600)
    assert f and f[0].type == "loitering" and f[0].evidence["max_radius_nm"] <= 0.6
    in_port = ctx(circling(), place=lambda lat, lon: {"kind": "port", "name": "Testport"})
    f, s = det.detect_loiter(in_port, gap_s=600)
    assert f == [] and "Testport" in s[0].reason
    assert det.detect_loiter(ctx(circling(), cls="fishing"), gap_s=600) == ([], [])


# -- identity / destination --------------------------------------------------------------------
def test_identity_change_and_imo_conflict() -> None:
    hist = [{"observed_at": T0, "msg_type": "ShipStaticData", "name": "A", "imo": 9074729, "call_sign": "X",
             "ship_type_code": 70},
            {"observed_at": T0 + timedelta(hours=1), "msg_type": "ShipStaticData", "name": "B", "imo": 9074729,
             "call_sign": "X", "ship_type_code": 70},
            {"observed_at": T0 + timedelta(hours=2), "msg_type": "StaticDataReport", "name": "C", "imo": None,
             "call_sign": "X", "ship_type_code": 70}]
    f, _ = det.detect_identity_change(ctx([], static_history=hist))
    assert [(x.evidence["field"], x.evidence["before"]["value"], x.evidence["after"]["value"]) for x in f] == \
        [("name", "A", "B")]  # different message types are not compared
    rows = [{"imo": 9074729, "mmsi": 1, "lat": 50.0, "lon": -1.0, "event_time": T0},
            {"imo": 9074729, "mmsi": 2, "lat": 51.0, "lon": -1.0, "event_time": T0 + timedelta(minutes=5)}]
    f, _ = det.detect_imo_conflicts(rows)
    assert {x.mmsi for x in f} == {1, 2} and all(x.severity == "high" for x in f)
    rows[1]["lat"] = 50.01  # 0.6 nm apart: plausibly the same ship re-registered
    assert det.detect_imo_conflicts(rows)[0] == []


def test_destination_inconsistency() -> None:
    pts = line(181, sog=12, cog=270)  # 36 nm west in 3 h
    port_east = {"id": 1, "name": "EASTPORT", "lat": 50.0, "lon": 0.5}
    f, _ = det.detect_destination_inconsistency(ctx(pts), port_east)
    assert f and f[0].evidence["distance_to_port_nm"]["after"] > f[0].evidence["distance_to_port_nm"]["before"]
    port_west = {"id": 2, "name": "WESTPORT", "lat": 50.0, "lon": -5.0}
    assert det.detect_destination_inconsistency(ctx(pts), port_west)[0] == []


# -- pairs ------------------------------------------------------------------------------------------
def test_rendezvous_requires_sea_going_hulls() -> None:
    a = [Fix(t=T0 + timedelta(minutes=i), lat=50.0, lon=-1.0, sog=0.5) for i in range(60)]
    b = [Fix(t=T0 + timedelta(minutes=i), lat=50.002, lon=-1.0, sog=0.4) for i in range(60)]
    end = T0 + timedelta(minutes=59)
    no_place = lambda lat, lon: None  # noqa: E731
    f, _ = det.detect_rendezvous(1, 2, "tanker", "tanker", a, b, T0, end, no_place, a_len=180, b_len=120)
    assert len(f) == 2 and f[0].evidence["other_mmsi"] == 2
    f, s = det.detect_rendezvous(1, 2, "tanker", None, a, b, T0, end, no_place, a_len=180, b_len=120)
    assert f == [] and "unknown" in s[0].reason
    f, s = det.detect_rendezvous(1, 2, "tanker", "cargo", a, b, T0, end, no_place, a_len=180, b_len=20)
    assert f == [] and "< 50 m" in s[0].reason
    assert det.detect_rendezvous(1, 2, "tanker", "tug", a, b, T0, end, no_place, 180, 30) == ([], [])


def test_collision_risk_gates() -> None:
    a = Fix(t=T0, lat=50.0, lon=-1.0, sog=10, cog=90)
    blat, blon = destination(50.0, -1.0, 90, 1.5)
    b = Fix(t=T0, lat=blat, lon=blon, sog=10, cog=270)  # head-on, 1.5 nm, TCPA 4.5 min
    no_place = lambda lat, lon: None  # noqa: E731
    f, _ = det.detect_collision_risk(1, 2, a, b, no_place, a_len=200, b_len=150)
    assert len(f) == 2 and f[0].severity == "high" and f[0].evidence["cpa"]["tcpa_min"] == pytest.approx(4.5, abs=0.2)
    assert "size" in det.detect_collision_risk(1, 2, a, b, no_place, a_len=200, b_len=None)[1][0].reason
    stale = Fix(t=T0 - timedelta(minutes=5), lat=blat, lon=blon, sog=10, cog=270)
    assert "stale" in det.detect_collision_risk(1, 2, a, stale, no_place, a_len=200, b_len=150)[1][0].reason


def test_run_all_requires_explained_findings() -> None:
    f, _ = det.run_vessel_detectors(ctx(line(30)), [], BASES, 600)
    assert all(x.evidence and x.method and x.dedupe_key for x in f)


# -- cleaning / segmentation --------------------------------------------------------------------
def test_spike_removed_and_reported() -> None:
    pts = line(10)
    spike = Fix(t=pts[5].t, lat=55.0, lon=-1.0, sog=12)
    kept, dropped = remove_spikes([*pts[:5], spike, *pts[6:]])
    assert len(kept) == 9 and dropped[0]["lat"] == 55.0 and dropped[0]["reason"] == "spike"
    cleaned, report = clean_trajectory([*pts, pts[3]])
    assert report["duplicates_removed"] == 1 and len(cleaned) == 10


def test_stationary_jitter_smoothed_moving_untouched() -> None:
    still = [Fix(t=T0 + timedelta(minutes=i), lat=50.0 + (0.0001 if i == 2 else 0), lon=-1.0, sog=0.1)
             for i in range(5)]
    sm = smooth_stationary(still)
    assert sm[2].lat == 50.0
    moving = line(5)
    assert smooth_stationary(moving) == moving


def test_resample_fixed_marks_unobserved() -> None:
    pts = [Fix(t=T0, lat=50, lon=-1, sog=5), Fix(t=T0 + timedelta(hours=2), lat=50.1, lon=-1, sog=5)]
    out = resample_fixed(pts, 1800, max_gap_s=600)
    assert out[0] is not None and out[1] is None and out[-1] is not None


@pytest.mark.parametrize(("nav", "port", "anch", "kind"), [
    (5, None, None, "moored"), (1, None, None, "at_anchor"),
    (0, None, {"name": "Anch A"}, "at_anchor"), (None, {"name": "P"}, None, "moored"), (None, None, None, "stopped"),
])
def test_classify_stop(nav: int | None, port: Any, anch: Any, kind: str) -> None:
    k, basis = classify_stop({"nav_status": nav}, port, anch)
    assert k == kind and basis


def test_voyage_between_port_calls() -> None:
    leg = line(60, sog=10)  # 10 nm in 1 h
    stop_a = {"start": (T0 - timedelta(minutes=30)).isoformat(), "end": (T0 - timedelta(minutes=1)).isoformat(),
              "port": {"id": 1, "name": "A", "country": None}}
    stop_b = {"start": (leg[-1].t + timedelta(minutes=1)).isoformat(),
              "end": (leg[-1].t + timedelta(minutes=30)).isoformat(), "port": {"id": 2, "name": "B", "country": None}}
    v = segment_voyages(leg, [stop_a, stop_b], 600, T0 - timedelta(hours=1), T0 + timedelta(hours=3))
    assert len(v) == 1 and v[0]["complete"] and v[0]["origin_port"]["name"] == "A"
    assert v[0]["destination_port"]["name"] == "B" and v[0]["distance_nm"] == pytest.approx(9.8, rel=0.05)
