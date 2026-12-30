"""Config-driven regions and feed subscription boxes (``config/regions.yaml``)."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, field_validator

Box = tuple[tuple[float, float], tuple[float, float]]


class Region(BaseModel):
    id: str
    name: str
    enabled: bool = True
    global_: bool = False
    boxes: list[Box]
    # Smaller boxes to request from the feed, whose free tier caps the total area. Empty: use ``boxes``.
    subscribe: list[Box] = []

    model_config = {"populate_by_name": True}

    @field_validator("boxes")
    @classmethod
    def _has_box(cls, boxes: list[Box]) -> list[Box]:
        if not boxes:
            raise ValueError("region needs at least one box")
        return boxes

    @field_validator("boxes", "subscribe")
    @classmethod
    def _valid_boxes(cls, boxes: list[Box]) -> list[Box]:
        for (lat_min, lon_min), (lat_max, lon_max) in boxes:
            if not (-90 <= lat_min < lat_max <= 90):
                raise ValueError(f"bad latitude range {lat_min}..{lat_max}")
            if not (-180 <= lon_min < lon_max <= 180):
                raise ValueError(f"bad longitude range {lon_min}..{lon_max}")
        return boxes

    def contains(self, lat: float, lon: float) -> bool:
        return any(
            b[0][0] <= lat <= b[1][0] and b[0][1] <= lon <= b[1][1] for b in self.boxes
        )


def load_regions(path: str | Path, allow_global: bool = False) -> list[Region]:
    """Return enabled regions. A ``global`` region needs ``allow_global`` as well."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    regions: list[Region] = []
    for item in raw.get("regions", []):
        item = dict(item)
        item["global_"] = bool(item.pop("global", False))
        region = Region.model_validate(item)
        if not region.enabled:
            continue
        if region.global_ and not allow_global:
            raise ValueError(
                f"region '{region.id}' is global; set INGEST_ALLOW_GLOBAL=true to subscribe to it"
            )
        regions.append(region)
    if not regions:
        raise ValueError(f"no enabled regions in {path}")
    return regions


def subscription_boxes(regions: list[Region]) -> list[list[list[float]]]:
    return [[list(b[0]), list(b[1])] for r in regions for b in (r.subscribe or r.boxes)]


def box_area(boxes: list[list[list[float]]]) -> float:
    """Total square degrees, the unit the feed's area cap uses."""
    return sum((b[1][0] - b[0][0]) * (b[1][1] - b[0][1]) for b in boxes)


def region_of(regions: list[Region], lat: float, lon: float) -> str:
    for region in regions:
        if region.contains(lat, lon):
            return region.id
    return "outside"
