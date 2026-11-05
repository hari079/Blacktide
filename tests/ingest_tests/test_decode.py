from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

from ingest.decode import (
    clean_text,
    decode_eta,
    decode_message,
    decode_rot,
    parse_time_utc,
    valid_imo,
)
from ingest.mid import flag_for_mmsi, mid_of, station_kind
from ingest.models import PositionFix, Reject, StaticReport
from ingest.shiptypes import decode_nav_status, decode_ship_type

from .conftest import RECEIVED, make_position_msg


def test_parse_time_utc_nanoseconds() -> None:
    t = parse_time_utc("2026-11-04 18:04:41.648064757 +0000 UTC")
    assert t == datetime(2026, 11, 4, 18, 4, 41, 648064, tzinfo=UTC)


def test_parse_time_utc_offset_and_garbage() -> None:
    assert parse_time_utc("2026-11-04 20:00:00 +0200 UTC") == datetime(2026, 11, 4, 18, tzinfo=UTC)
    assert parse_time_utc("not a time") is None
    assert parse_time_utc(None) is None


def test_clean_text_strips_ais_padding() -> None:
    assert clean_text("NEW PROSPERITY      ") == "NEW PROSPERITY"
    assert clean_text("ABC@@@@") == "ABC"
    assert clean_text("   ") is None
    assert clean_text(None) is None


def test_rot_decoding() -> None:
    assert decode_rot(-128) is None
    assert decode_rot(0) == 0.0
    assert decode_rot(5) == 1.1
    assert decode_rot(-5) == -1.1


def test_imo_checksum() -> None:
    assert valid_imo(9074729)  # canonical example
    assert valid_imo(1083190)  # recorded PACIFIC SPIRIT
    assert not valid_imo(9074728)
    assert not valid_imo(0)
    assert not valid_imo(123)


def test_eta_rolls_into_next_year() -> None:
    ref = datetime(2026, 12, 20, tzinfo=UTC)
    assert decode_eta({"Month": 1, "Day": 5, "Hour": 10, "Minute": 30}, ref) == datetime(
        2027, 1, 5, 10, 30, tzinfo=UTC
    )
    assert decode_eta({"Month": 0, "Day": 0, "Hour": 24, "Minute": 60}, ref) is None
    assert decode_eta({"Month": 2, "Day": 30, "Hour": 1, "Minute": 1}, ref) is None


def test_mid_and_flag() -> None:
    assert mid_of(232013572) == 232
    assert flag_for_mmsi(232013572)[1].iso2 == "GB"  # type: ignore[union-attr]
    assert flag_for_mmsi(563001001)[1].name == "Singapore"  # type: ignore[union-attr]
    assert mid_of(111232500) == 232 and station_kind(111232500) == "sar_aircraft"
    assert mid_of(992351234) == 235 and station_kind(992351234) == "aton"
    assert mid_of(970012345) is None and station_kind(970012345) == "sart"
    assert flag_for_mmsi(200000000) == (200, None)  # unassigned MID -> no guess


def test_ship_type_and_nav_status() -> None:
    assert decode_ship_type(30) == ("Fishing", "fishing")
    assert decode_ship_type(35)[1] == "military"
    assert decode_ship_type(52) == ("Tug", "tug")
    assert decode_ship_type(70) == ("Cargo", "cargo")
    assert decode_ship_type(81) == ("Tanker, hazardous category A", "tanker")
    assert decode_ship_type(69)[1] == "passenger"
    assert decode_ship_type(0) == (None, None)
    assert decode_nav_status(1) == "At anchor"
    assert decode_nav_status(99) is None


def test_decode_position_report() -> None:
    [fix] = decode_message(make_position_msg(), RECEIVED)
    assert isinstance(fix, PositionFix)
    assert fix.mmsi == 232013572
    assert fix.event_time == datetime(2026, 11, 4, 18, 5, 48, 368140, tzinfo=UTC)
    assert fix.received_at == RECEIVED
    assert (fix.lat, fix.lon, fix.sog, fix.cog, fix.heading) == (50.86, -1.31, 10.0, 90.0, 90)


def test_decode_missing_payload_is_malformed() -> None:
    [rej] = decode_message({"MessageType": "PositionReport", "Message": {}}, RECEIVED)
    assert isinstance(rej, Reject) and rej.reason == "malformed"


def test_subscription_confirmation_ignored() -> None:
    assert decode_message({"MessageType": "SubscriptionConfirmation"}, RECEIVED) == []


def test_decode_recorded_traffic(recorded_messages: list[dict]) -> None:
    """Every recorded real message decodes without rejects; types map as expected."""
    kinds: Counter[str] = Counter()
    for msg in recorded_messages:
        for rec in decode_message(msg, RECEIVED):
            assert not isinstance(rec, Reject), rec
            kinds[type(rec).__name__] += 1
    assert kinds["PositionFix"] == 107  # 88 class A + 19 class B
    assert kinds["StaticReport"] == 66  # 55 ShipStaticData + 11 StaticDataReport


def test_ship_static_data_fields(recorded_messages: list[dict]) -> None:
    msg = next(m for m in recorded_messages if m.get("MetaData", {}).get("MMSI") == 538011716
               and m["MessageType"] == "ShipStaticData")
    [rep] = decode_message(msg, RECEIVED)
    assert isinstance(rep, StaticReport)
    assert rep.name == "PACIFIC SPIRIT"
    assert rep.imo == 1083190 and rep.call_sign == "V7A3347"
    assert rep.ship_type_code == 80
    assert (rep.length_m, rep.beam_m) == (183, 32)
    assert rep.draught_m == 9.2
    assert rep.destination == "AEPA SGP"
    assert rep.eta == datetime(2026, 11, 4, 16, 49, tzinfo=UTC)


def test_static_data_report_part_b(recorded_messages: list[dict]) -> None:
    msg = next(m for m in recorded_messages if m.get("MetaData", {}).get("MMSI") == 232013572
               and m["MessageType"] == "StaticDataReport")
    [rep] = decode_message(msg, RECEIVED)
    assert isinstance(rep, StaticReport)
    assert rep.name is None  # part A not valid in this message
    assert rep.call_sign == "MCMK4" and rep.ship_type_code == 37
    assert (rep.length_m, rep.beam_m) == (13, 4)
