"""Static geographic reference: distance to coast (Natural Earth coastline) and to nearest port."""

from __future__ import annotations

import json
import math
from functools import lru_cache
from pathlib import Path

import httpx
import numpy as np
import psycopg
from shapely.geometry import shape
from sklearn.neighbors import BallTree

ROOT = Path(__file__).resolve().parents[1]
REF = ROOT / "data" / "reference"
COASTLINE_URL = ("https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson/"
                 "ne_50m_coastline.geojson")
EARTH_KM = 6371.0


def fetch_coastline(path: Path = REF / "ne_50m_coastline.geojson") -> Path:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        r = httpx.get(COASTLINE_URL, timeout=60, follow_redirects=True,
                      headers={"User-Agent": "AquaTrace/0.1 (https://github.com/hari079/AquaTrace)"})
        r.raise_for_status()
        path.write_bytes(r.content)
    return path


class Coast:
    """Distance to the 1:50m coastline (km), via a haversine BallTree over coastline vertices
    densified to <= ~2 km spacing (error ~1 km; the coastline itself is generalised at 1:50m)."""

    def __init__(self, path: Path | None = None, spacing_deg: float = 0.02) -> None:
        doc = json.loads((path or fetch_coastline()).read_text(encoding="utf-8"))
        pts: list[tuple[float, float]] = []
        for f in doc["features"]:
            geom = shape(f["geometry"])
            parts = getattr(geom, "geoms", [geom])
            for line in parts:
                dense = line.segmentize(spacing_deg)
                pts.extend((y, x) for x, y in dense.coords)
        arr = np.radians(np.array(pts, dtype=float))
        self.tree = BallTree(arr, metric="haversine")
        self.vertices = len(pts)

    def distance_km(self, lat: float | np.ndarray, lon: float | np.ndarray) -> np.ndarray:
        la, lo = np.atleast_1d(lat).astype(float), np.atleast_1d(lon).astype(float)
        d, _ = self.tree.query(np.radians(np.c_[la, lo]), k=1)
        return d[:, 0] * EARTH_KM


class Ports:
    def __init__(self, lat: np.ndarray, lon: np.ndarray) -> None:
        self.tree = BallTree(np.radians(np.c_[lat, lon]), metric="haversine") if len(lat) else None

    @classmethod
    def from_db(cls, dsn: str) -> Ports:
        with psycopg.connect(dsn) as conn:
            rows = conn.execute("SELECT ST_Y(center::geometry), ST_X(center::geometry) FROM ports "
                                "WHERE center IS NOT NULL").fetchall()
        arr = np.array(rows, dtype=float) if rows else np.zeros((0, 2))
        return cls(arr[:, 0], arr[:, 1])

    def distance_km(self, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
        if self.tree is None:
            return np.full(len(lat), np.nan)
        d, _ = self.tree.query(np.radians(np.c_[lat, lon]), k=1)
        return d[:, 0] * EARTH_KM


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * EARTH_KM * math.asin(min(1.0, math.sqrt(a)))


@lru_cache(maxsize=1)
def coast() -> Coast:
    return Coast()
