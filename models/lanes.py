"""Traffic lanes learned with HDBSCAN, and a per-fix deviation-from-lane score.

Moving fixes (SOG >= 3 kn) are embedded as (x_km, y_km, h*cos(cog), h*sin(cog)) in a local
frame, so traffic in opposite directions forms separate lanes (used for maps and lane
statistics). A fix's deviation is the distance to the nearest *training fix* whose direction
is within 45 deg (direction-conditioned density, exact via per-heading-sector BallTrees). It is reported as a
calibration percentile, and is ``None`` outside the model's coverage (no lane point within
30 km). Lanes are regional: a model trained on Danish waters says nothing about the
English Channel.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.cluster import HDBSCAN
from sklearn.neighbors import BallTree

EARTH_KM = 6371.0
HEADING_WEIGHT_KM = 3.0
KM_PER_DEG = EARTH_KM * math.pi / 180
DIRECTION_TOL_DEG = 45.0
COVERAGE_KM = 30.0
SECTOR_DEG = 45.0
N_SECTORS = 8


@dataclass
class LaneModel:
    lat0: float
    lon0: float
    lane_lat: np.ndarray
    lane_lon: np.ndarray
    lane_cog: np.ndarray
    lane_id: np.ndarray
    lanes: list[dict[str, Any]]
    calib_quantiles: np.ndarray
    tree: BallTree
    # One BallTree per 45-degree heading sector, so the nearest direction-compatible lane point is exact
    # even inside dense lanes of the opposite direction (wrong-way traffic).
    sector_trees: list[tuple[BallTree, np.ndarray] | None] = field(default_factory=list)
    ref_cog: np.ndarray = field(default_factory=lambda: np.zeros(0))

    def deviation_km(self, lat: np.ndarray, lon: np.ndarray, cog: np.ndarray, k: int = 20) -> np.ndarray:
        """Exact distance to the nearest lane point whose direction is within 45 deg; NaN outside
        coverage (> 30 km from any lane point) or without COG."""
        if len(lat) == 0:
            return np.zeros(0)
        q = np.radians(np.c_[lat, lon])
        d_any, _ = self.tree.query(q, k=1)
        out = np.full(len(lat), np.nan)
        for i in range(len(lat)):
            if np.isnan(cog[i]) or d_any[i, 0] * EARTH_KM > COVERAGE_KM:
                continue
            best = math.inf
            centre = int((cog[i] % 360) // SECTOR_DEG)
            for s in (centre - 1, centre, centre + 1):  # sectors overlapping cog +- 45 deg
                entry = self.sector_trees[s % N_SECTORS] if self.sector_trees else None
                if entry is None:
                    continue
                tree, idx_map = entry
                kk = min(k, len(idx_map))
                d, j = tree.query(q[i:i + 1], k=kk)
                cogs = self.ref_cog[idx_map[j[0]]]
                ok = np.abs((cogs - cog[i] + 180) % 360 - 180) <= DIRECTION_TOL_DEG
                if ok.any():
                    best = min(best, float(d[0][ok][0]) * EARTH_KM)
            out[i] = best if best < math.inf else COVERAGE_KM  # no compatible lane nearby: maximal deviation
        return out

    def percentile(self, dev_km: np.ndarray) -> np.ndarray:
        p = np.interp(dev_km, self.calib_quantiles, np.linspace(0, 1, len(self.calib_quantiles)))
        return np.where(np.isnan(dev_km), np.nan, p)

    def geojson(self) -> dict[str, Any]:
        return {"type": "FeatureCollection", "features": [
            {"type": "Feature", "geometry": {"type": "LineString", "coordinates": ln["line"]},
             "properties": {k: v for k, v in ln.items() if k != "line"}} for ln in self.lanes if len(ln["line"]) >= 2]}

    def save(self, path: Path) -> None:
        joblib.dump(self, path / "model.joblib")

    @staticmethod
    def load(path: Path) -> LaneModel:
        model: LaneModel = joblib.load(path / "model.joblib")
        return model


def _local(lat: np.ndarray, lon: np.ndarray, lat0: float, lon0: float) -> tuple[np.ndarray, np.ndarray]:
    return ((lon - lon0 + 540) % 360 - 180) * KM_PER_DEG * math.cos(math.radians(lat0)), (lat - lat0) * KM_PER_DEG


def _polyline(lat: np.ndarray, lon: np.ndarray, lat0: float, lon0: float, bins: int = 20) -> list[list[float]]:
    x, y = _local(lat, lon, lat0, lon0)
    pts = np.c_[x, y]
    c = pts.mean(axis=0)
    _, _, vt = np.linalg.svd(pts - c, full_matrices=False)
    t = (pts - c) @ vt[0]
    edges = np.quantile(t, np.linspace(0, 1, bins + 1))
    line = []
    for a, b in zip(edges[:-1], edges[1:], strict=True):
        m = (t >= a) & (t <= b)
        if m.sum() >= 3:
            line.append([round(float(np.median(lon[m])), 5), round(float(np.median(lat[m])), 5)])
    return line


def train_lanes(lat: np.ndarray, lon: np.ndarray, cog: np.ndarray, cls: np.ndarray,
                calib: tuple[np.ndarray, np.ndarray, np.ndarray], min_cluster_size: int = 40,
                max_points: int = 25_000, seed: int = 7) -> LaneModel:
    rng = np.random.default_rng(seed)
    # Deviation is measured against *all* training fixes (direction-conditioned density, bounded to
    # max_ref points); HDBSCAN lanes on a subsample give the structure for maps and lane statistics.
    max_ref = 600_000
    ref = rng.choice(len(lat), max_ref, replace=False) if len(lat) > max_ref else np.arange(len(lat))
    ref_lat, ref_lon, ref_cog = lat[ref], lon[ref], cog[ref]
    if len(lat) > max_points:
        pick = rng.choice(len(lat), max_points, replace=False)
        lat, lon, cog, cls = lat[pick], lon[pick], cog[pick], cls[pick]
    lat0, lon0 = float(np.median(lat)), float(np.median(lon))
    x, y = _local(lat, lon, lat0, lon0)
    r = np.radians(cog)
    feats = np.c_[x, y, HEADING_WEIGHT_KM * np.cos(r), HEADING_WEIGHT_KM * np.sin(r)]
    labels = HDBSCAN(min_cluster_size=min_cluster_size, min_samples=10).fit_predict(feats)
    keep = labels >= 0
    lanes = []
    for lid in sorted(set(labels[keep])):
        m = labels == lid
        mean_dir = math.degrees(math.atan2(np.sin(r[m]).mean(), np.cos(r[m]).mean())) % 360
        vals, counts = np.unique(cls[m], return_counts=True)
        lanes.append({"lane_id": int(lid), "points": int(m.sum()), "direction_deg": round(mean_dir, 1),
                      "classes": {str(v): int(c) for v, c in zip(vals, counts, strict=True)},
                      "line": _polyline(lat[m], lon[m], lat0, lon0)})
    tree = BallTree(np.radians(np.c_[ref_lat, ref_lon]), metric="haversine")
    model = LaneModel(lat0, lon0, lat[keep], lon[keep], cog[keep], labels[keep], lanes, np.zeros(1001), tree,
                      build_sector_trees(ref_lat, ref_lon, ref_cog), ref_cog)
    c_lat, c_lon, c_cog = calib
    dev = model.deviation_km(c_lat, c_lon, c_cog)
    dev = dev[~np.isnan(dev)]
    model.calib_quantiles = np.quantile(dev, np.linspace(0, 1, 1001)) if len(dev) else np.linspace(0, 50, 1001)
    return model


def build_sector_trees(lat: np.ndarray, lon: np.ndarray, cog: np.ndarray
                       ) -> list[tuple[BallTree, np.ndarray] | None]:
    sectors: list[tuple[BallTree, np.ndarray] | None] = []
    sec = ((cog % 360) // SECTOR_DEG).astype(int)
    for s in range(N_SECTORS):
        idx = np.flatnonzero(sec == s)
        sectors.append((BallTree(np.radians(np.c_[lat[idx], lon[idx]]), metric="haversine"), idx) if len(idx) else None)
    return sectors


def nearest_any_km(train_lat: np.ndarray, train_lon: np.ndarray, lat: np.ndarray, lon: np.ndarray) -> np.ndarray:
    """Baseline: distance to the nearest training fix of any direction (pure density)."""
    tree = BallTree(np.radians(np.c_[train_lat, train_lon]), metric="haversine")
    d, _ = tree.query(np.radians(np.c_[lat, lon]), k=1)
    return d[:, 0] * EARTH_KM
