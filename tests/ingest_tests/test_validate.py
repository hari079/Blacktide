from __future__ import annotations

from datetime import timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from ingest.decode import decode_message
from ingest.metrics import IngestionMetrics
from ingest.models import PositionFix, Reject, StaticReport
from ingest.validate import Validator, haversine_nm, sanitize_kinematics

from .conftest import NOW, RECEIVED, make_position_msg


def fix(**kw: object) -> PositionFix:
    defaults: dict[str, object] = {
        "mmsi": 232013572, "event_time": NOW - timedelta(seconds=10), "received_at": NOW,
        "lat": 50.0, "lon": -1.0, "msg_type": "PositionReport", "sog": 10.0, "cog": 90.0,
        "heading": 90,
    }
    defaults.update(kw)
    return PositionFix(**defaults)  # type: ignore[arg-type]


def reason(result: PositionFix | StaticReport | Reject) -> str | None:
    return result.reason if isinstance(result, Reject) else None


@pytest.fixture
def v() -> Validator:
    return Validator(IngestionMetrics())


@pytest.mark.parametrize("mmsi", [12345678, 1_000_000_000, 0, -5])
def test_mmsi_must_be_nine_digits(v: Validator, mmsi: int) -> None:
    assert reason(v.validate_position(fix(mmsi=mmsi), NOW)) == "invalid_mmsi"
    assert v.metrics.rejects_total["invalid_mmsi"] == 1


@pytest.mark.parametrize(("lat", "lon", "why"), [
    (91.0, -1.0, "position_unavailable"),
    (50.0, 181.0, "position_unavailable"),
    (None, -1.0, "position_unavailable"),
    (95.0, -1.0, "lat_out_of_range"),
    (50.0, -200.0, "lon_out_of_range"),
    (0.0, 0.0, "null_island"),
])
def test_position_rules(v: Validator, lat: float | None, lon: float, why: str) -> None:
    assert reason(v.validate_position(fix(lat=lat, lon=lon), NOW)) == why


def test_timestamp_rules(v: Validator) -> None:
    assert reason(v.validate_position(fix(event_time=None), NOW)) == "missing_timestamp"
    assert reason(v.validate_position(fix(event_time=NOW + timedelta(seconds=61)), NOW)) == "future_timestamp"
    assert reason(v.validate_position(fix(event_time=NOW + timedelta(seconds=59)), NOW)) is None
    assert reason(v.validate_position(fix(mmsi=232000001, event_time=NOW - timedelta(days=2)), NOW)) == "stale_timestamp"


def test_received_at_and_event_time_both_kept(v: Validator) -> None:
    out = v.validate_position(fix(), NOW)
    assert isinstance(out, PositionFix)
    assert out.received_at == NOW and out.event_time == NOW - timedelta(seconds=10)


def test_sentinels_become_null(v: Validator) -> None:
    out = v.validate_position(fix(sog=102.3, cog=360.0, heading=511, rot_raw=-128, rot=None,
                                  nav_status=15), NOW)
    assert isinstance(out, PositionFix)
    assert (out.sog, out.cog, out.heading, out.rot) == (None, None, None, None)
    assert out.nav_status == 15  # 15 is a defined code ("not defined"), kept
    assert v.metrics.flags_total["sog_not_available"] == 1
    assert v.metrics.flags_total["heading_not_available"] == 1


def test_duplicates_rejected(v: Validator) -> None:
    assert isinstance(v.validate_position(fix(), NOW), PositionFix)
    assert reason(v.validate_position(fix(), NOW)) == "duplicate"


def test_late_data_stored_but_flagged(v: Validator) -> None:
    v.validate_position(fix(event_time=NOW - timedelta(seconds=10)), NOW)
    late = v.validate_position(fix(event_time=NOW - timedelta(seconds=300), lat=50.001), NOW)
    assert isinstance(late, PositionFix) and late.is_late
    too_late = v.validate_position(fix(event_time=NOW - timedelta(hours=2), lat=50.002), NOW)
    assert reason(too_late) == "too_late"


def test_late_fix_does_not_reset_jump_state(v: Validator) -> None:
    v.validate_position(fix(event_time=NOW - timedelta(seconds=60), lat=50.0), NOW)
    v.validate_position(fix(event_time=NOW - timedelta(seconds=120), lat=55.0), NOW)  # late, far
    nxt = v.validate_position(fix(event_time=NOW - timedelta(seconds=30), lat=50.001), NOW)
    assert isinstance(nxt, PositionFix) and not nxt.suspect_jump


def test_teleport_flagged_not_dropped(v: Validator) -> None:
    v.validate_position(fix(event_time=NOW - timedelta(seconds=60), lat=50.0, lon=-1.0), NOW)
    # ~60 nm in 50 s  -> ~4300 kn
    jump = v.validate_position(fix(event_time=NOW - timedelta(seconds=10), lat=51.0, lon=-1.0), NOW)
    assert isinstance(jump, PositionFix)
    assert jump.suspect_jump and jump.implied_speed_knots and jump.implied_speed_knots > 1000
    assert v.metrics.flags_total["suspect_jump"] == 1


def test_normal_motion_not_flagged(v: Validator) -> None:
    v.validate_position(fix(event_time=NOW - timedelta(seconds=70), lat=50.0), NOW)
    # 0.05 deg lat = 3 nm in 60 s -> 180 kn: flagged; 0.003 deg = 0.18 nm in 60 s -> 10.8 kn: fine
    ok = v.validate_position(fix(event_time=NOW - timedelta(seconds=10), lat=50.003), NOW)
    assert isinstance(ok, PositionFix) and not ok.suspect_jump


def test_sar_aircraft_threshold_higher(v: Validator) -> None:
    mmsi = 111232500
    v.validate_position(fix(mmsi=mmsi, event_time=NOW - timedelta(seconds=70), lat=50.0), NOW)
    # 0.03 deg = 1.8 nm in 60 s -> 108 kn: normal for an aircraft
    out = v.validate_position(fix(mmsi=mmsi, event_time=NOW - timedelta(seconds=10), lat=50.03), NOW)
    assert isinstance(out, PositionFix) and not out.suspect_jump


def test_class_specific_threshold_from_static(v: Validator) -> None:
    v = Validator(IngestionMetrics(), jump_knots={"pleasure": 10.0})
    rep = StaticReport(mmsi=232013572, observed_at=NOW, received_at=NOW, msg_type="StaticDataReport",
                       ship_type_code=37)
    v.validate_static(rep, NOW)
    assert v.jump_threshold(232013572) == 10.0


def test_static_validation(v: Validator) -> None:
    rep = StaticReport(mmsi=12, observed_at=NOW, received_at=NOW, msg_type="ShipStaticData")
    assert reason(v.validate_static(rep, NOW)) == "invalid_mmsi"
    rep = StaticReport(mmsi=232013572, observed_at=NOW, received_at=NOW, msg_type="ShipStaticData",
                       draught_m=25.5, imo_raw=1234567, imo=None)
    out = v.validate_static(rep, NOW)
    assert isinstance(out, StaticReport)
    assert v.metrics.flags_total["imo_invalid"] == 1


def test_recorded_traffic_is_deterministic(recorded_messages: list[dict]) -> None:
    """Replay of real traffic: identical counts on every run."""
    def run() -> tuple[int, int, dict[str, int]]:
        v = Validator(IngestionMetrics())
        pos = static = 0
        for msg in recorded_messages:
            for rec in decode_message(msg, RECEIVED):
                if isinstance(rec, PositionFix):
                    pos += isinstance(v.validate_position(rec, RECEIVED), PositionFix)
                elif isinstance(rec, StaticReport):
                    static += isinstance(v.validate_static(rec, RECEIVED), StaticReport)
        return pos, static, dict(v.metrics.rejects_total)

    first = run()
    assert first == run()
    assert first[0] + sum(first[2].values()) == 107
    assert first[1] == 66


def test_decoded_message_round_trip(v: Validator) -> None:
    [rec] = decode_message(make_position_msg(TrueHeading=511, Sog=102.3), RECEIVED)
    assert isinstance(rec, PositionFix)
    out = v.validate_position(rec, RECEIVED)
    assert isinstance(out, PositionFix) and out.heading is None and out.sog is None


# -- property tests -----------------------------------------------------------

finite = st.floats(allow_nan=False, allow_infinity=False, width=32)


@given(sog=st.one_of(st.none(), finite), cog=st.one_of(st.none(), finite),
       heading=st.one_of(st.none(), st.integers(-1000, 1000)),
       nav=st.one_of(st.none(), st.integers(-5, 40)))
def test_sanitized_kinematics_always_in_range(sog: float | None, cog: float | None,
                                              heading: int | None, nav: int | None) -> None:
    f = fix(sog=sog, cog=cog, heading=heading, nav_status=nav)
    sanitize_kinematics(f)
    assert f.sog is None or 0 <= f.sog < 102.3
    assert f.cog is None or 0 <= f.cog < 360
    assert f.heading is None or 0 <= f.heading <= 359
    assert f.nav_status is None or 0 <= f.nav_status <= 15


@given(lat=st.floats(-1000, 1000, allow_nan=False), lon=st.floats(-1000, 1000, allow_nan=False))
def test_accepted_positions_always_valid(lat: float, lon: float) -> None:
    out = Validator(IngestionMetrics()).validate_position(fix(lat=lat, lon=lon), NOW)
    if isinstance(out, PositionFix):
        assert -90 <= lat <= 90 and -180 <= lon <= 180
        assert not (lat == 0 and lon == 0)


@given(st.floats(-89, 89), st.floats(-179, 179), st.floats(-89, 89), st.floats(-179, 179))
def test_haversine_symmetric_and_bounded(a: float, b: float, c: float, d: float) -> None:
    dist = haversine_nm(a, b, c, d)
    assert dist == pytest.approx(haversine_nm(c, d, a, b), abs=1e-6)
    assert 0 <= dist <= 10_808  # half the Earth's circumference in nm
