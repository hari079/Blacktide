"""Vessel photo resolution.

Priority (highest first):

1. Operator-supplied / licensed images: ``{PHOTOS_DIR}/{imo}.jpg`` or ``{mmsi}.jpg``
   (``.jpeg``/``.png``/``.webp`` too), with an optional sidecar ``{name}.json``
   holding ``{"license": ..., "attribution": ...}``. Checked on every request.
2. Cached provider results in ``vessel_photos`` (Wikimedia Commons via Wikidata),
   written by the enrichment worker (``python -m enrich``), never in the request path.
3. A type-based silhouette (``is_placeholder=true``) so the UI can say "illustrative image".

Scraping MarineTraffic/VesselFinder etc. is deliberately not supported (terms of service).
A licensed commercial provider can be added as another ``PhotoProvider``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

SILHOUETTES = {
    "cargo", "container", "tanker", "passenger", "fishing", "tug", "naval", "sailing",
    "pleasure", "sar", "unknown",
}
SILHOUETTE_DIR = Path(__file__).resolve().parents[1] / "assets" / "silhouettes"
_EXTS = (".jpg", ".jpeg", ".png", ".webp")


class Photo(BaseModel):
    url: str
    thumbnail_url: str | None
    source: str = Field(description="operator | wikimedia_commons | silhouette | <provider>")
    license: str | None
    attribution: str | None
    is_placeholder: bool = Field(description="true for silhouettes: show as 'illustrative image'")
    verified: bool = Field(description="true when matched by a unique identifier (IMO/MMSI)")
    source_page: str | None = None


@dataclass(slots=True)
class VesselRef:
    mmsi: int
    imo: int | None
    name: str | None
    vessel_class: str | None
    ship_type_code: int | None


@dataclass(slots=True)
class PhotoCandidate:
    url: str
    thumbnail_url: str | None
    source: str
    license: str | None
    attribution: str | None
    provider_ref: str
    verified: bool
    source_page: str | None = None
    public_info: dict[str, Any] | None = None


class PhotoProvider(Protocol):
    name: str

    async def lookup(self, vessel: VesselRef) -> PhotoCandidate | None: ...


def silhouette_class(vessel_class: str | None, ship_type_code: int | None) -> str:
    if vessel_class == "military":
        return "naval"
    if vessel_class == "pleasure":
        return "sailing" if ship_type_code == 36 else "pleasure"
    if vessel_class in SILHOUETTES:
        return vessel_class
    return "unknown"


def silhouette_photo(vessel_class: str | None, ship_type_code: int | None, base_url: str = "") -> Photo:
    cls = silhouette_class(vessel_class, ship_type_code)
    url = f"{base_url}/api/v1/assets/silhouettes/{cls}.svg"
    return Photo(url=url, thumbnail_url=url, source="silhouette", license="CC0-1.0",
                 attribution="AquaTrace illustrative silhouette", is_placeholder=True, verified=False)


def local_photo(photos_dir: str | Path, mmsi: int, imo: int | None, base_url: str = "") -> Photo | None:
    base = Path(photos_dir)
    for key in ([str(imo)] if imo else []) + [str(mmsi)]:
        for ext in _EXTS:
            path = base / f"{key}{ext}"
            if path.is_file():
                meta: dict[str, Any] = {}
                sidecar = base / f"{key}.json"
                if sidecar.is_file():
                    try:
                        meta = json.loads(sidecar.read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        meta = {}
                url = f"{base_url}/api/v1/assets/photos/{path.name}"
                return Photo(
                    url=url, thumbnail_url=url, source="operator",
                    license=meta.get("license") or "operator-supplied",
                    attribution=meta.get("attribution"), is_placeholder=False, verified=True,
                )
    return None


def resolve_photo(row: dict[str, Any], photos_dir: str | Path, base_url: str = "") -> Photo:
    """Pick the best photo for an API response. ``row`` holds vessel + joined photo columns."""
    local = local_photo(photos_dir, row["mmsi"], row.get("imo"), base_url)
    if local:
        return local
    if row.get("photo_url"):
        thumb = row.get("photo_thumbnail_url")
        if row.get("photo_cache_path"):
            thumb = f"{base_url}/api/v1/assets/photo-cache/{Path(row['photo_cache_path']).name}"
        return Photo(
            url=row["photo_url"], thumbnail_url=thumb, source=row["photo_source"],
            license=row.get("photo_license"), attribution=row.get("photo_attribution"),
            is_placeholder=False, verified=bool(row.get("photo_verified")),
            source_page=row.get("photo_provider_ref"),
        )
    return silhouette_photo(row.get("vessel_class"), row.get("ship_type_code"), base_url)
