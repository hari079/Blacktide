"""Small geodesy helpers (spherical Earth; adequate for AIS-scale distances)."""

from __future__ import annotations

import math

EARTH_RADIUS_NM = 3440.065
NM_PER_DEG_LAT = 60.0


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_NM * math.asin(min(1.0, math.sqrt(a)))


def destination(lat: float, lon: float, bearing_deg: float, dist_nm: float) -> tuple[float, float]:
    """Great-circle destination point."""
    d = dist_nm / EARTH_RADIUS_NM
    b = math.radians(bearing_deg)
    p1, l1 = math.radians(lat), math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    lon2 = (math.degrees(l2) + 540) % 360 - 180
    return math.degrees(p2), lon2


def to_local_nm(lat: float, lon: float, lat0: float, lon0: float) -> tuple[float, float]:
    """Equirectangular projection around (lat0, lon0) -> (east_nm, north_nm)."""
    dlon = (lon - lon0 + 540) % 360 - 180
    return dlon * NM_PER_DEG_LAT * math.cos(math.radians(lat0)), (lat - lat0) * NM_PER_DEG_LAT


def velocity_nm_h(sog: float, cog: float) -> tuple[float, float]:
    rad = math.radians(cog)
    return sog * math.sin(rad), sog * math.cos(rad)


def angle_diff(a: float, b: float) -> float:
    """Smallest signed difference b - a in degrees, in (-180, 180]."""
    d = (b - a + 180) % 360 - 180
    return 180.0 if d == -180 else d
