"""Datasets for the ML layer: loading, live-rate thinning, 1-min resampling, windows, splits.

Sources:
* DMA (Danish Maritime Authority) days reduced by ``scripts/fetch_dma.py`` (Parquet).
* The live database (``vessel_positions``, source ``aisstream``).

Deployment matching: AISStream delivers a fix per vessel every ~3-4 min, DMA every few
seconds. DMA tracks are thinned to a live-like reporting interval *before* features are
computed, so models see the same kind of input in training and in production.

Splits are strictly chronological. A window belongs to the split containing its *end*;
prediction samples are dropped if any target time crosses into the next split.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import psycopg

from models.reference import Coast, Ports

ROOT = Path(__file__).resolve().parents[1]
DMA_DIR = ROOT / "data" / "processed" / "dma"
CLASSES = ["cargo", "tanker", "passenger", "fishing", "tug", "pleasure", "other", "unknown"]
STEP_S = 60
KM_PER_DEG = 6371.0 * math.pi / 180  # spherical Earth, consistent with analytics.geo
WINDOW_STEPS = 30          # 30-minute windows
STRIDE_STEPS = 10
MAX_INTERP_GAP_S = 600     # never interpolate across > 10 min of silence
HORIZONS_MIN = (5, 15, 30, 60)
KM_PER_NM = 1.852

FEATURES = [
    "sog_mean", "sog_std", "sog_max", "accel_abs_mean", "accel_abs_max", "jerk_abs_mean",
    "turn_abs_mean", "turn_abs_max", "cog_change_std", "straightness", "gyration_km",
    "speed_mismatch", "log_dist_coast_km", "log_dist_port_km", "hour_sin", "hour_cos",
    "observed_frac", "fixes_per_hour",
] + [f"class_{c}" for c in CLASSES]
# Location/time-independent subset used for behavioural similarity.
BEHAVIOUR = ["sog_mean", "sog_std", "sog_max", "accel_abs_mean", "accel_abs_max", "jerk_abs_mean",
             "turn_abs_mean", "turn_abs_max", "cog_change_std", "straightness", "gyration_km", "speed_mismatch"]


@dataclass(frozen=True)
class Split:
    train: tuple[datetime, datetime]
    calib: tuple[datetime, datetime]
    test: tuple[datetime, datetime]

    def __post_init__(self) -> None:
        if not (self.train[0] < self.train[1] <= self.calib[0] < self.calib[1] <= self.test[0] < self.test[1]):
            raise ValueError("split must be chronological and non-overlapping: train < calib < test")

    def name_of(self, t: datetime) -> str | None:
        for name, (a, b) in (("train", self.train), ("calib", self.calib), ("test", self.test)):
            if a <= t < b:
                return name
        return None

    def as_dict(self) -> dict[str, list[str]]:
        return {k: [v[0].isoformat(), v[1].isoformat()] for k, v in
                (("train", self.train), ("calib", self.calib), ("test", self.test))}


# -- loading ---------------------------------------------------------------------------------
def load_dma(days: list[str]) -> pd.DataFrame:
    frames = []
    for d in days:
        df = pd.read_parquet(DMA_DIR / f"{d}.parquet",
                             columns=["t", "mmsi", "lat", "lon", "sog", "cog", "nav", "vessel_class", "length"])
        df["source"] = f"dma:{d}"
        frames.append(df)
    out = pd.concat(frames, ignore_index=True)
    out["vessel_class"] = out["vessel_class"].fillna("unknown")
    return out.sort_values(["mmsi", "t"]).reset_index(drop=True)


def load_db(dsn: str, start: datetime, end: datetime) -> pd.DataFrame:
    with psycopg.connect(dsn) as conn:
        rows = conn.execute("""
            SELECT vp.event_time AS t, vp.mmsi, vp.lat, vp.lon, vp.sog_knots AS sog, vp.cog_degrees AS cog,
                   vp.nav_status AS nav, COALESCE(v.vessel_class, 'unknown') AS vessel_class, v.length_m AS length
            FROM vessel_positions vp LEFT JOIN vessels v USING (mmsi)
            WHERE vp.event_time >= %s AND vp.event_time < %s AND vp.source = 'aisstream'
              AND NOT vp.suspect_jump AND NOT vp.is_late
            ORDER BY vp.mmsi, vp.event_time""", (start, end)).fetchall()
    df = pd.DataFrame(rows, columns=["t", "mmsi", "lat", "lon", "sog", "cog", "nav", "vessel_class", "length"])
    df["source"] = "aisstream"
    for c in ("lat", "lon", "sog", "cog"):
        df[c] = df[c].astype(float)
    return df


def thin_like_live(t_s: np.ndarray, rng: np.random.Generator, median_s: float = 200.0,
                   sigma: float = 0.6) -> np.ndarray:
    """Indices of fixes kept so intervals follow a log-normal around ``median_s`` (live AISStream rate)."""
    keep = [0]
    nxt = t_s[0] + float(np.clip(rng.lognormal(math.log(median_s), sigma), 20, 1200))
    for i in range(1, len(t_s)):
        if t_s[i] >= nxt:
            keep.append(i)
            nxt = t_s[i] + float(np.clip(rng.lognormal(math.log(median_s), sigma), 20, 1200))
    return np.asarray(keep)


# -- resampling ------------------------------------------------------------------------------
@dataclass
class Grid:
    """One vessel on a 1-minute grid. ``obs`` is False where the vessel was not observed."""

    mmsi: int
    vessel_class: str
    length: float | None
    source: str
    t0: int                      # epoch seconds of grid[0]
    lat: np.ndarray
    lon: np.ndarray
    sog: np.ndarray
    cog: np.ndarray
    obs: np.ndarray
    raw_t: np.ndarray            # epoch seconds of the real fixes
    meta: dict[str, Any] = field(default_factory=dict)

    def time(self, i: int) -> datetime:
        return pd.Timestamp(self.t0 + i * STEP_S, unit="s", tz="UTC").to_pydatetime()


def _unwrap_deg(a: np.ndarray) -> np.ndarray:
    return np.degrees(np.unwrap(np.radians(a)))


def epoch_s(t: pd.Series) -> np.ndarray:
    """Epoch seconds, independent of the datetime unit (ns/us) pandas uses internally."""
    ts = pd.to_datetime(t, utc=True)
    return ((ts - pd.Timestamp(0, tz="UTC")).dt.total_seconds()).to_numpy().astype(np.int64)


def to_grid(g: pd.DataFrame) -> Grid | None:
    t = epoch_s(g["t"])
    if len(t) < 3:
        return None
    t0 = int(t[0] // STEP_S * STEP_S)
    grid_t = np.arange(t0, int(t[-1]) + 1, STEP_S)
    lat = np.interp(grid_t, t, g["lat"].to_numpy(float))
    lon = np.interp(grid_t, t, _unwrap_deg(g["lon"].to_numpy(float)))
    lon = (lon + 180) % 360 - 180
    sog_raw = g["sog"].to_numpy(float)
    ok = ~np.isnan(sog_raw)
    sog = np.interp(grid_t, t[ok], sog_raw[ok]) if ok.sum() >= 2 else np.full(len(grid_t), np.nan)
    cog_raw = g["cog"].to_numpy(float)
    okc = ~np.isnan(cog_raw)
    cog = (np.interp(grid_t, t[okc], _unwrap_deg(cog_raw[okc])) % 360) if okc.sum() >= 2 \
        else np.full(len(grid_t), np.nan)
    # observed where the surrounding real fixes are <= MAX_INTERP_GAP_S apart
    idx = np.searchsorted(t, grid_t, side="right")
    prev_t = t[np.clip(idx - 1, 0, len(t) - 1)]
    next_t = t[np.clip(idx, 0, len(t) - 1)]
    obs = (next_t - prev_t <= MAX_INTERP_GAP_S) | (grid_t == prev_t)
    first = g.iloc[0]
    length = first["length"] if "length" in g and not pd.isna(first["length"]) else None
    return Grid(int(first["mmsi"]), str(first["vessel_class"]), length, str(first["source"]), t0, lat, lon,
                sog, cog, obs, t)


def grids(df: pd.DataFrame, thin_median_s: float | None = None, seed: int = 7,
          min_sog_any: float = 0.0) -> Iterator[Grid]:
    rng = np.random.default_rng(seed)
    for _, g in df.groupby("mmsi", sort=False):
        if thin_median_s:
            g = g.iloc[thin_like_live(epoch_s(g["t"]), rng, thin_median_s)]
        if min_sog_any and not (g["sog"] >= min_sog_any).any():
            continue
        gr = to_grid(g)
        if gr is not None:
            yield gr


# -- window features ---------------------------------------------------------------------
def local_km(lat: np.ndarray, lon: np.ndarray, lat0: float, lon0: float) -> tuple[np.ndarray, np.ndarray]:
    dlon = (lon - lon0 + 540) % 360 - 180
    return dlon * KM_PER_DEG * math.cos(math.radians(lat0)), (lat - lat0) * KM_PER_DEG


def window_features(gr: Grid, s: int, coast: Coast, ports: Ports) -> np.ndarray:
    e = s + WINDOW_STEPS
    lat, lon, sog, cog = gr.lat[s:e], gr.lon[s:e], gr.sog[s:e], gr.cog[s:e]
    x, y = local_km(lat, lon, lat[0], lon[0])
    step_km = np.hypot(np.diff(x), np.diff(y))
    path = step_km.sum()
    derived_kn = step_km / KM_PER_NM * 60  # per-minute steps -> knots
    sog_f = np.where(np.isnan(sog), np.r_[derived_kn, derived_kn[-1:]], sog)
    accel = np.diff(sog_f)                  # knots per minute
    jerk = np.diff(accel)
    turn = (np.diff(cog) + 180) % 360 - 180 if not np.isnan(cog).all() else np.zeros(len(cog) - 1)
    turn = np.nan_to_num(turn)
    net = math.hypot(x[-1] - x[0], y[-1] - y[0])
    cx, cy = x.mean(), y.mean()
    gyr = float(np.sqrt(np.mean((x - cx) ** 2 + (y - cy) ** 2)))
    mismatch = float(np.nanmean(np.abs(derived_kn - sog_f[1:]))) if path > 0.05 else 0.0
    mid = s + WINDOW_STEPS // 2
    dist_coast = float(coast.distance_km(gr.lat[mid], gr.lon[mid])[0])
    dist_port = float(ports.distance_km(np.array([gr.lat[mid]]), np.array([gr.lon[mid]]))[0])
    t_mid = gr.t0 + mid * STEP_S
    solar_h = ((t_mid / 3600) + gr.lon[mid] / 15) % 24
    t_start, t_end = gr.t0 + s * STEP_S, gr.t0 + e * STEP_S
    fixes = int(((gr.raw_t >= t_start) & (gr.raw_t < t_end)).sum())
    cls = gr.vessel_class if gr.vessel_class in CLASSES else "unknown"
    vals = [
        float(np.mean(sog_f)), float(np.std(sog_f)), float(np.max(sog_f)),
        float(np.mean(np.abs(accel))), float(np.max(np.abs(accel))), float(np.mean(np.abs(jerk))),
        float(np.mean(np.abs(turn))), float(np.max(np.abs(turn))), float(np.std(turn)),
        net / path if path > 0.05 else 1.0, gyr, mismatch,
        math.log1p(dist_coast), math.log1p(dist_port if not math.isnan(dist_port) else 500.0),
        math.sin(2 * math.pi * solar_h / 24), math.cos(2 * math.pi * solar_h / 24),
        float(gr.obs[s:e].mean()), fixes * 60 / (WINDOW_STEPS * STEP_S / 60),
    ] + [1.0 if c == cls else 0.0 for c in CLASSES]
    return np.asarray(vals, dtype=np.float32)


def shape_descriptor(gr: Grid, s: int, n: int = 8) -> np.ndarray:
    """Heading-aligned, scale-normalised track shape (n points) + normalised speed profile (n)."""
    e = s + WINDOW_STEPS
    x, y = local_km(gr.lat[s:e], gr.lon[s:e], gr.lat[s], gr.lon[s])
    ang = math.atan2(y[-1] - y[0], x[-1] - x[0]) if math.hypot(x[-1], y[-1]) > 0.05 else 0.0
    c, si = math.cos(-ang), math.sin(-ang)
    xr, yr = x * c - y * si, x * si + y * c
    scale = max(float(np.hypot(xr, yr).max()), 0.05)
    idx = np.linspace(0, WINDOW_STEPS - 1, n).astype(int)
    sog = np.nan_to_num(gr.sog[s:e])
    return np.r_[xr[idx] / scale, yr[idx] / scale, sog[idx] / max(float(sog.max()), 1.0)].astype(np.float32)


@dataclass
class WindowSet:
    X: np.ndarray
    shapes: np.ndarray
    meta: pd.DataFrame          # mmsi, vessel_class, source, start, end, split, lat, lon, sog, cog


def build_windows(gs: list[Grid], split: Split | None, coast: Coast, ports: Ports,
                  min_obs: float = 0.8, min_fixes: int = 3, stride: int = STRIDE_STEPS) -> WindowSet:
    feats, shapes, meta = [], [], []
    for gr in gs:
        n = len(gr.lat)
        for s in range(0, n - WINDOW_STEPS + 1, stride):
            e = s + WINDOW_STEPS
            if gr.obs[s:e].mean() < min_obs:
                continue
            t_start, t_end = gr.t0 + s * STEP_S, gr.t0 + e * STEP_S
            if int(((gr.raw_t >= t_start) & (gr.raw_t < t_end)).sum()) < min_fixes:
                continue
            end_dt = gr.time(e - 1)
            sp = split.name_of(end_dt) if split else None
            if split and (sp is None or split.name_of(gr.time(s)) != sp):
                continue  # straddles a split boundary
            feats.append(window_features(gr, s, coast, ports))
            shapes.append(shape_descriptor(gr, s))
            meta.append({"mmsi": gr.mmsi, "vessel_class": gr.vessel_class, "source": gr.source,
                         "start": gr.time(s), "end": end_dt, "split": sp, "lat": float(gr.lat[e - 1]),
                         "lon": float(gr.lon[e - 1]), "sog": float(np.nan_to_num(gr.sog[e - 1])),
                         "cog": float(np.nan_to_num(gr.cog[e - 1])), "length": gr.length, "grid_start": s})
    return WindowSet(np.asarray(feats, dtype=np.float32).reshape(-1, len(FEATURES)),
                     np.asarray(shapes, dtype=np.float32).reshape(-1, 24), pd.DataFrame(meta))


# -- prediction samples -------------------------------------------------------------------
@dataclass
class PredSet:
    X: np.ndarray            # (N, WINDOW_STEPS, 6): x, y (km rel. to last), sog/20, sin cog, cos cog, obs
    Y: np.ndarray            # (N, len(HORIZONS), 2): x, y (km rel. to last) at each horizon
    last: np.ndarray         # (N, 4): lat, lon, sog, cog of the last input step
    split: np.ndarray        # (N,) "train" | "calib" | "test"
    vessel_class: np.ndarray


def build_pred(gs: list[Grid], split: Split, stride: int = 15, min_sog: float = 2.0) -> PredSet:
    hmax = max(HORIZONS_MIN)
    xs, ys, lasts, sps, cls = [], [], [], [], []
    for gr in gs:
        n = len(gr.lat)
        for s in range(0, n - WINDOW_STEPS - hmax, stride):
            e = s + WINDOW_STEPS  # input steps [s, e), last input index e-1
            li = e - 1
            if gr.obs[s:e].mean() < 0.9 or not all(gr.obs[li + h] for h in HORIZONS_MIN):
                continue
            if np.isnan(gr.sog[li]) or np.isnan(gr.cog[li]) or gr.sog[li] < min_sog:
                continue
            sp = split.name_of(gr.time(s))
            if sp is None or split.name_of(gr.time(li + hmax)) != sp:
                continue  # input and targets must lie in the same split
            x, y = local_km(gr.lat[s:e], gr.lon[s:e], gr.lat[li], gr.lon[li])
            cog = np.radians(np.nan_to_num(gr.cog[s:e]))
            xs.append(np.c_[x, y, np.nan_to_num(gr.sog[s:e]) / 20, np.sin(cog), np.cos(cog), gr.obs[s:e]])
            tx, ty = local_km(np.array([gr.lat[li + h] for h in HORIZONS_MIN]),
                              np.array([gr.lon[li + h] for h in HORIZONS_MIN]), gr.lat[li], gr.lon[li])
            ys.append(np.c_[tx, ty])
            lasts.append([gr.lat[li], gr.lon[li], gr.sog[li], gr.cog[li]])
            sps.append(sp)
            cls.append(gr.vessel_class)
    return PredSet(np.asarray(xs, np.float32).reshape(-1, WINDOW_STEPS, 6),
                   np.asarray(ys, np.float32).reshape(-1, len(HORIZONS_MIN), 2),
                   np.asarray(lasts, np.float64).reshape(-1, 4), np.asarray(sps), np.asarray(cls))
