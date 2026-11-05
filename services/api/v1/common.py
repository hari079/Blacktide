"""Response envelope, provenance metadata and cursor pagination shared by all v1 routes."""

from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from typing import Any, Generic, Literal, TypeVar

from fastapi import HTTPException
from pydantic import BaseModel, Field

T = TypeVar("T")
Source = Literal["aisstream", "simulated", "derived", "mixed", "static"]


class Meta(BaseModel):
    """Provenance on every response."""

    source: Source = Field(description="Where the data came from. `derived` = computed by AquaTrace.")
    generated_at: datetime
    data_age_seconds: float | None = Field(
        default=None, description="Seconds since the newest underlying record was received"
    )
    method: str | None = Field(default=None, description="Algorithm used for derived values")
    window: str | None = Field(default=None, description="Time window used for derived values")
    notes: list[str] = Field(default_factory=list, description="Caveats a UI should surface")


class Envelope(BaseModel, Generic[T]):  # noqa: UP046 - explicit Generic keeps pydantic schema names stable
    data: T
    meta: Meta


class Page(BaseModel, Generic[T]):  # noqa: UP046
    data: list[T]
    next_cursor: str | None = Field(description="Pass as `cursor` to fetch the next page; null at the end")
    meta: Meta


class ErrorBody(BaseModel):
    error: str
    detail: str | None = None
    correlation_id: str | None = None


class NotImplementedBody(BaseModel):
    error: Literal["not_implemented"] = "not_implemented"
    detail: str
    planned_phase: int


def make_meta(
    source: Source = "aisstream",
    newest: datetime | None = None,
    *,
    method: str | None = None,
    window: str | None = None,
    notes: list[str] | None = None,
) -> Meta:
    now = datetime.now(UTC)
    age = round(max(0.0, (now - newest).total_seconds()), 1) if newest else None
    return Meta(source=source, generated_at=now, data_age_seconds=age, method=method,
                window=window, notes=notes or [])


def encode_cursor(values: list[Any]) -> str:
    raw = json.dumps(values, default=lambda v: v.isoformat() if isinstance(v, datetime) else str(v))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str | None, n: int) -> list[Any] | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        values = json.loads(base64.urlsafe_b64decode(padded.encode()))
    except (ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail="invalid cursor") from exc
    if not isinstance(values, list) or len(values) != n:
        raise HTTPException(status_code=400, detail="invalid cursor")
    return values


def parse_bbox(bbox: str | None) -> tuple[float, float, float, float] | None:
    """``min_lat,min_lon,max_lat,max_lon`` (same order as AISStream / regions.yaml)."""
    if not bbox:
        return None
    try:
        min_lat, min_lon, max_lat, max_lon = (float(p) for p in bbox.split(","))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="bbox must be min_lat,min_lon,max_lat,max_lon") from exc
    if not (-90 <= min_lat < max_lat <= 90 and -180 <= min_lon < max_lon <= 180):
        raise HTTPException(status_code=422, detail="bbox out of range or inverted")
    return min_lat, min_lon, max_lat, max_lon


WINDOWS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400}


def window_seconds(window: str) -> int:
    if window not in WINDOWS:
        raise HTTPException(status_code=422, detail=f"window must be one of {sorted(WINDOWS)}")
    return WINDOWS[window]
