"""Internal records flowing from the decoder through validation to the writer."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(slots=True)
class PositionFix:
    mmsi: int
    event_time: datetime | None
    received_at: datetime
    lat: float | None
    lon: float | None
    msg_type: str
    sog: float | None = None
    cog: float | None = None
    heading: float | None = None
    rot_raw: int | None = None
    rot: float | None = None
    nav_status: int | None = None
    position_accuracy: bool | None = None
    source: str = "aisstream"
    # Set by validation.
    suspect_jump: bool = False
    implied_speed_knots: float | None = None
    is_late: bool = False
    region: str | None = None


@dataclass(slots=True)
class StaticReport:
    mmsi: int
    observed_at: datetime | None
    received_at: datetime
    msg_type: str
    name: str | None = None
    call_sign: str | None = None
    imo: int | None = None
    imo_raw: int | None = None
    ship_type_code: int | None = None
    dim_a: int | None = None
    dim_b: int | None = None
    dim_c: int | None = None
    dim_d: int | None = None
    draught_m: float | None = None
    destination: str | None = None
    eta: datetime | None = None
    source: str = "aisstream"

    @property
    def length_m(self) -> int | None:
        if self.dim_a is None or self.dim_b is None:
            return None
        total = self.dim_a + self.dim_b
        return total or None

    @property
    def beam_m(self) -> int | None:
        if self.dim_c is None or self.dim_d is None:
            return None
        total = self.dim_c + self.dim_d
        return total or None


@dataclass(slots=True)
class Reject:
    reason: str
    msg_type: str
    received_at: datetime
    mmsi: int | None = None
    event_time: datetime | None = None
    detail: str | None = None
    raw: dict[str, Any] | None = field(default=None, repr=False)


Record = PositionFix | StaticReport
