"""Validation and normalisation of decoded AIS records.

Every rule either nulls a field (AIS "not available" sentinels), flags a record
(``suspect_jump``, ``is_late``) or rejects it with a reason. Each outcome
increments a metric; rejects are persisted to ``ais_rejects`` by the writer.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ingest.metrics import IngestionMetrics
from ingest.mid import station_kind
from ingest.models import PositionFix, Reject, StaticReport
from ingest.shiptypes import decode_ship_type

# AIS "not available" sentinel values (ITU-R M.1371).
LAT_NA = 91.0
LON_NA = 181.0
SOG_NA = 102.3
COG_NA = 360.0
HEADING_NA = 511

EARTH_RADIUS_NM = 3440.065

# Implied-speed thresholds for teleport detection, by vessel class / station kind.
DEFAULT_JUMP_KNOTS: dict[str, float] = {
    "default": 60.0,
    "passenger": 60.0,  # includes high-speed craft (code 40-49)
    "sar_aircraft": 600.0,
}
# Ignore jumps shorter than this: GPS jitter between near-simultaneous fixes.
MIN_JUMP_NM = 0.05


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_NM * math.asin(min(1.0, math.sqrt(a)))


def valid_mmsi(mmsi: int | None) -> bool:
    return mmsi is not None and 100_000_000 <= mmsi <= 999_999_999


def sanitize_kinematics(fix: PositionFix) -> list[str]:
    """Null out sentinel / impossible kinematic values in place. Returns nulled field names."""
    checks = {
        "sog": fix.sog is not None and (fix.sog < 0 or fix.sog >= SOG_NA - 0.05),
        "cog": fix.cog is not None and (fix.cog < 0 or fix.cog >= COG_NA),
        "heading": fix.heading is not None and (fix.heading < 0 or fix.heading > 359),
        "rot": fix.rot_raw == -128,
        "nav_status": fix.nav_status is not None and not 0 <= fix.nav_status <= 15,
    }
    nulled = [name for name, bad in checks.items() if bad]
    for name in nulled:
        setattr(fix, name, None)
    return nulled


@dataclass(slots=True)
class _Last:
    event_time: datetime
    lat: float
    lon: float


class Validator:
    def __init__(
        self,
        metrics: IngestionMetrics | None = None,
        *,
        max_future_s: float = 60.0,
        max_age_s: float = 86_400.0,
        late_window_s: float = 3_600.0,
        jump_knots: dict[str, float] | None = None,
        dedup_cache_size: int = 200_000,
    ) -> None:
        self.metrics = metrics or IngestionMetrics()
        self.max_future = timedelta(seconds=max_future_s)
        self.max_age = timedelta(seconds=max_age_s)
        self.late_window = timedelta(seconds=late_window_s)
        self.jump_knots = {**DEFAULT_JUMP_KNOTS, **(jump_knots or {})}
        self._dedup: OrderedDict[tuple[int, datetime, float, float], None] = OrderedDict()
        self._dedup_max = dedup_cache_size
        self._last: dict[int, _Last] = {}
        self._class: dict[int, str] = {}

    # -- state priming (on startup, from vessel_latest / vessels) -----------
    def prime_last(self, mmsi: int, event_time: datetime, lat: float, lon: float) -> None:
        self._last[mmsi] = _Last(event_time, lat, lon)

    def prime_class(self, mmsi: int, vessel_class: str | None) -> None:
        if vessel_class:
            self._class[mmsi] = vessel_class

    def vessel_class(self, mmsi: int) -> str | None:
        return self._class.get(mmsi)

    def _reject(self, reason: str, rec: PositionFix | StaticReport, detail: str | None = None,
                raw: dict[str, Any] | None = None) -> Reject:
        self.metrics.on_reject(reason)
        event_time = rec.event_time if isinstance(rec, PositionFix) else rec.observed_at
        return Reject(reason, rec.msg_type, rec.received_at, rec.mmsi, event_time, detail, raw)

    def jump_threshold(self, mmsi: int) -> float:
        if station_kind(mmsi) == "sar_aircraft":
            return self.jump_knots["sar_aircraft"]
        cls = self._class.get(mmsi)
        return self.jump_knots.get(cls or "default", self.jump_knots["default"])

    def _check_time(self, rec: PositionFix | StaticReport, t: datetime | None,
                    now: datetime) -> Reject | None:
        if t is None:
            return self._reject("missing_timestamp", rec)
        if t > now + self.max_future:
            return self._reject("future_timestamp", rec, f"{(t - now).total_seconds():.0f}s ahead")
        if t < now - self.max_age:
            return self._reject("stale_timestamp", rec, f"{(now - t).total_seconds():.0f}s old")
        return None

    # -- positions ---------------------------------------------------------
    def validate_position(self, fix: PositionFix, now: datetime | None = None) -> PositionFix | Reject:
        now = now or datetime.now(UTC)
        if not valid_mmsi(fix.mmsi):
            return self._reject("invalid_mmsi", fix, str(fix.mmsi))
        if fix.lat is None or fix.lon is None or fix.lat == LAT_NA or fix.lon == LON_NA:
            return self._reject("position_unavailable", fix)
        if not -90.0 <= fix.lat <= 90.0:
            return self._reject("lat_out_of_range", fix, str(fix.lat))
        if not -180.0 <= fix.lon <= 180.0:
            return self._reject("lon_out_of_range", fix, str(fix.lon))
        if abs(fix.lat) < 1e-9 and abs(fix.lon) < 1e-9:
            return self._reject("null_island", fix)
        bad_time = self._check_time(fix, fix.event_time, now)
        if bad_time:
            return bad_time
        assert fix.event_time is not None

        for field in sanitize_kinematics(fix):
            self.metrics.on_flag(f"{field}_not_available")

        key = (fix.mmsi, fix.event_time, round(fix.lat, 6), round(fix.lon, 6))
        if key in self._dedup:
            return self._reject("duplicate", fix)
        self._dedup[key] = None
        if len(self._dedup) > self._dedup_max:
            self._dedup.popitem(last=False)

        last = self._last.get(fix.mmsi)
        if last is not None and fix.event_time < last.event_time:
            if last.event_time - fix.event_time > self.late_window:
                return self._reject("too_late", fix, f"{(last.event_time - fix.event_time)} behind latest")
            fix.is_late = True
            self.metrics.on_flag("late")
            return fix  # stored, but never overwrites latest or jump state

        if last is not None:
            dist = haversine_nm(last.lat, last.lon, fix.lat, fix.lon)
            if dist > MIN_JUMP_NM:
                dt_h = max((fix.event_time - last.event_time).total_seconds(), 1.0) / 3600.0
                speed = dist / dt_h
                if speed > self.jump_threshold(fix.mmsi):
                    fix.suspect_jump = True
                    fix.implied_speed_knots = round(speed, 1)
                    self.metrics.on_flag("suspect_jump")
        self._last[fix.mmsi] = _Last(fix.event_time, fix.lat, fix.lon)
        return fix

    # -- static ------------------------------------------------------------
    def validate_static(self, rep: StaticReport, now: datetime | None = None) -> StaticReport | Reject:
        now = now or datetime.now(UTC)
        if not valid_mmsi(rep.mmsi):
            return self._reject("invalid_mmsi", rep, str(rep.mmsi))
        bad_time = self._check_time(rep, rep.observed_at, now)
        if bad_time:
            return bad_time
        if rep.imo_raw is not None and rep.imo is None:
            self.metrics.on_flag("imo_invalid")
        if rep.ship_type_code is not None:
            _, cls = decode_ship_type(rep.ship_type_code)
            if cls:
                self._class[rep.mmsi] = cls
        for attr in ("dim_a", "dim_b", "dim_c", "dim_d"):
            v = getattr(rep, attr)
            if v is not None and v < 0:
                setattr(rep, attr, None)
        if rep.draught_m is not None and not 0 < rep.draught_m < 30:
            rep.draught_m = None
            self.metrics.on_flag("draught_implausible")
        return rep
