"""Decode AISStream JSON messages into raw ``PositionFix`` / ``StaticReport`` records.

This layer only extracts fields; sentinel handling and plausibility rules live in
``ingest.validate``. Message shapes verified against live traffic on 2026-11-04::

    {"MessageType": "PositionReport",
     "MetaData": {"MMSI": 477699100, "ShipName": "...", "latitude": 1.16,
                  "longitude": 103.79, "time_utc": "2026-11-04 18:04:41.648064757 +0000 UTC"},
     "Message": {"PositionReport": {"UserID": 477699100, "Latitude": ..., "Longitude": ...,
                 "Sog": 10.9, "Cog": 52.9, "TrueHeading": 55, "RateOfTurn": 5,
                 "NavigationalStatus": 4, "Timestamp": 37, ...}}}

Note ``Timestamp`` inside the report is only the UTC *second* (0-59), so the event
time comes from ``MetaData.time_utc``.
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from ingest.models import PositionFix, Record, Reject, StaticReport

POSITION_TYPES = {
    "PositionReport",
    "StandardClassBPositionReport",
    "ExtendedClassBPositionReport",
}
STATIC_TYPES = {"ShipStaticData", "StaticDataReport"}
SUBSCRIBED_TYPES = sorted(POSITION_TYPES | STATIC_TYPES)

_TIME_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s*([+-]\d{4}|Z)?"
)


def parse_time_utc(value: object) -> datetime | None:
    """Parse AISStream ``time_utc`` (nanosecond precision, Go format) to aware UTC."""
    if not isinstance(value, str):
        return None
    m = _TIME_RE.match(value.strip())
    if not m:
        return None
    date, clock, frac, offset = m.groups()
    micro = (frac or "0")[:6].ljust(6, "0")
    try:
        dt = datetime.fromisoformat(f"{date}T{clock}.{micro}")
    except ValueError:
        return None
    if offset and offset not in {"Z", "+0000", "-0000"}:
        sign = 1 if offset[0] == "+" else -1
        delta = timedelta(hours=int(offset[1:3]), minutes=int(offset[3:5]))
        return (dt - sign * delta).replace(tzinfo=UTC)
    return dt.replace(tzinfo=UTC)


def clean_text(value: object) -> str | None:
    """AIS 6-bit text is '@'-padded and space-padded; empty means unavailable."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.replace("@", " ").split())
    return text or None


def _num(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        f = float(value)
        return f if math.isfinite(f) else None
    return None


def _int(value: object) -> int | None:
    f = _num(value)
    return int(f) if f is not None else None


def decode_rot(raw: int | None) -> float | None:
    """ROT indicator -> degrees/minute. -128 = not available. +-127 = >5deg/30s, no TI."""
    if raw is None or raw == -128 or not -127 <= raw <= 127:
        return None
    rate = (raw / 4.733) ** 2
    return round(math.copysign(rate, raw), 1)


def valid_imo(imo: int | None) -> bool:
    """IMO numbers are 7 digits with a weighted check digit."""
    if imo is None or not 1_000_000 <= imo <= 9_999_999:
        return False
    digits = [int(c) for c in str(imo)]
    return sum(d * w for d, w in zip(digits[:6], range(7, 1, -1), strict=True)) % 10 == digits[6]


def decode_eta(eta: object, ref: datetime) -> datetime | None:
    """AIS ETA has no year. 0 month/day, hour 24, minute 60 mean "not available"."""
    if not isinstance(eta, dict):
        return None
    month, day, hour, minute = (_int(eta.get(k)) for k in ("Month", "Day", "Hour", "Minute"))
    if not month or not day or hour is None or minute is None:
        return None
    if not (1 <= month <= 12 and 1 <= day <= 31 and 0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    for year in (ref.year, ref.year + 1):
        try:
            candidate = datetime(year, month, day, hour, minute, tzinfo=UTC)
        except ValueError:
            return None
        # ETAs more than ~6 months in the past refer to next year.
        if candidate >= ref - timedelta(days=183):
            return candidate
    return None


def _dims(dim: object) -> tuple[int | None, int | None, int | None, int | None]:
    if not isinstance(dim, dict):
        return None, None, None, None
    return tuple(_int(dim.get(k)) for k in ("A", "B", "C", "D"))  # type: ignore[return-value]


def decode_message(msg: dict[str, Any], received_at: datetime) -> list[Record | Reject]:
    """Decode one AISStream message. Returns zero or more records/rejects."""
    msg_type = msg.get("MessageType")
    if not isinstance(msg_type, str):
        return [Reject("malformed", "unknown", received_at, detail="missing MessageType", raw=msg)]
    if msg_type not in POSITION_TYPES and msg_type not in STATIC_TYPES:
        return []  # SubscriptionConfirmation, unsubscribed types, etc.

    meta: dict[str, Any] = msg["MetaData"] if isinstance(msg.get("MetaData"), dict) else {}
    body_wrapper = msg.get("Message")
    body = body_wrapper.get(msg_type) if isinstance(body_wrapper, dict) else None
    if not isinstance(body, dict):
        return [Reject("malformed", msg_type, received_at, detail="missing payload", raw=msg)]

    mmsi = _int(body.get("UserID"))
    if mmsi is None:
        mmsi = _int(meta.get("MMSI"))
    if mmsi is None:
        return [Reject("malformed", msg_type, received_at, detail="missing MMSI", raw=msg)]
    event_time = parse_time_utc(meta.get("time_utc"))

    out: list[Record | Reject] = []
    if msg_type in POSITION_TYPES:
        rot_raw = _int(body.get("RateOfTurn"))
        accuracy = body.get("PositionAccuracy")
        out.append(
            PositionFix(
                mmsi=mmsi,
                event_time=event_time,
                received_at=received_at,
                lat=_num(body.get("Latitude")),
                lon=_num(body.get("Longitude")),
                msg_type=msg_type,
                sog=_num(body.get("Sog")),
                cog=_num(body.get("Cog")),
                heading=_num(body.get("TrueHeading")),
                rot_raw=rot_raw,
                rot=decode_rot(rot_raw),
                nav_status=_int(body.get("NavigationalStatus")),
                position_accuracy=accuracy if isinstance(accuracy, bool) else None,
            )
        )

    if msg_type == "ShipStaticData":
        a, b, c, d = _dims(body.get("Dimension"))
        imo_raw = _int(body.get("ImoNumber")) or None
        draught = _num(body.get("MaximumStaticDraught"))
        out.append(
            StaticReport(
                mmsi=mmsi,
                observed_at=event_time,
                received_at=received_at,
                msg_type=msg_type,
                name=clean_text(body.get("Name")),
                call_sign=clean_text(body.get("CallSign")),
                imo=imo_raw if valid_imo(imo_raw) else None,
                imo_raw=imo_raw,
                ship_type_code=_int(body.get("Type")) or None,
                dim_a=a, dim_b=b, dim_c=c, dim_d=d,
                draught_m=draught if draught else None,
                destination=clean_text(body.get("Destination")),
                eta=decode_eta(body.get("Eta"), event_time or received_at),
            )
        )
    elif msg_type == "StaticDataReport":
        report = StaticReport(mmsi=mmsi, observed_at=event_time, received_at=received_at,
                              msg_type=msg_type)
        part_a: dict[str, Any] = body["ReportA"] if isinstance(body.get("ReportA"), dict) else {}
        part_b: dict[str, Any] = body["ReportB"] if isinstance(body.get("ReportB"), dict) else {}
        if part_a.get("Valid"):
            report.name = clean_text(part_a.get("Name"))
        if part_b.get("Valid"):
            report.call_sign = clean_text(part_b.get("CallSign"))
            report.ship_type_code = _int(part_b.get("ShipType")) or None
            report.dim_a, report.dim_b, report.dim_c, report.dim_d = _dims(part_b.get("Dimension"))
        out.append(report)
    elif msg_type == "ExtendedClassBPositionReport":
        a, b, c, d = _dims(body.get("Dimension"))
        out.append(
            StaticReport(
                mmsi=mmsi, observed_at=event_time, received_at=received_at, msg_type=msg_type,
                name=clean_text(body.get("Name")), ship_type_code=_int(body.get("Type")) or None,
                dim_a=a, dim_b=b, dim_c=c, dim_d=d,
            )
        )
    return out
