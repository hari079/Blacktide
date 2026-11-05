"""Online scoring with promoted models (used by the analytics worker and the API).

Only promoted versions are served. If a model is not promoted (it failed its gate, or was
never trained), the corresponding signal is reported as unavailable with that reason.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

import numpy as np
import pandas as pd
import psycopg

from models import registry
from models.anomaly import AnomalyModel
from models.data import (
    CLASSES,
    FEATURES,
    HORIZONS_MIN,
    WINDOW_STEPS,
    Grid,
    local_km,
    shape_descriptor,
    to_grid,
    window_features,
)
from models.lanes import LaneModel
from models.predictor import LearnedPredictor, dead_reckoning, kalman_cv
from models.reference import Ports, coast
from models.risk import Signal, fuse, ramp, rules_signal
from models.similarity import SimilarityIndex

LANE_MODELS = ("lanes_live", "lanes_dma")


@lru_cache(maxsize=32)
def _load(name: str, version: str) -> Any:
    d = registry.model_dir(name, version)
    if name == "anomaly_iforest":
        return AnomalyModel.load(d)
    if name.startswith("lanes_"):
        return LaneModel.load(d)
    if name == "similarity_hnsw":
        return SimilarityIndex.load(d)
    if name in ("trajectory_lstm", "trajectory_transformer"):
        return LearnedPredictor.load(d)
    if name == "trajectory_kalman":
        return {**json.loads((d / "params.json").read_text()),
                "quantiles": json.loads((d / "calib_err_quantiles.json").read_text())}
    if name == "risk_fusion":
        return json.loads((d / "thresholds.json").read_text())
    raise KeyError(name)


def promoted(name: str) -> tuple[str, Any] | None:
    v = registry.promoted_version(name)
    return (v, _load(name, v)) if v else None


@lru_cache(maxsize=1)
def _ports(dsn: str) -> Ports:
    return Ports.from_db(dsn)


@dataclass
class LiveWindow:
    grid: Grid
    start: int
    features: np.ndarray
    shape: np.ndarray
    vessel_class: str
    last: dict[str, Any]


async def live_window(conn: psycopg.AsyncConnection[Any], dsn: str, mmsi: int, now: datetime | None = None
                      ) -> tuple[LiveWindow | None, str | None]:
    now = now or datetime.now(UTC)
    cur = await conn.execute("""
        SELECT vp.event_time AS t, vp.mmsi, vp.lat, vp.lon, vp.sog_knots AS sog, vp.cog_degrees AS cog,
               vp.nav_status AS nav, COALESCE(v.vessel_class, 'unknown') AS vessel_class, v.length_m AS length
        FROM vessel_positions vp LEFT JOIN vessels v USING (mmsi)
        WHERE vp.mmsi = %s AND vp.event_time > %s AND vp.event_time <= %s AND NOT vp.suspect_jump AND NOT vp.is_late
        ORDER BY vp.event_time""", (mmsi, now - timedelta(minutes=45), now))
    rows = await cur.fetchall()
    cols = [c.name for c in cur.description or []]
    df = pd.DataFrame([r if isinstance(r, dict) else dict(zip(cols, r, strict=True)) for r in rows])
    if len(df) < 3:
        return None, f"only {len(df)} positions in the last 45 min (need >= 3)"
    df["source"] = "aisstream"
    for c in ("lat", "lon", "sog", "cog"):
        df[c] = df[c].astype(float)
    df["vessel_class"] = df["vessel_class"].replace({"sar": "other", "military": "other"})
    g = to_grid(df)
    if g is None or len(g.lat) < WINDOW_STEPS:
        return None, "less than 30 minutes of track"
    s = len(g.lat) - WINDOW_STEPS
    if g.obs[s:].mean() < 0.8:
        return None, "gaps > 10 min in the last 30 min of track"
    feats = window_features(g, s, coast(), _ports(dsn))
    cls = g.vessel_class if g.vessel_class in CLASSES else "unknown"
    li = len(g.lat) - 1
    last = {"t": g.time(li).isoformat(), "lat": float(g.lat[li]), "lon": float(g.lon[li]),
            "sog": None if np.isnan(g.sog[li]) else round(float(g.sog[li]), 1),
            "cog": None if np.isnan(g.cog[li]) else round(float(g.cog[li]), 1)}
    return LiveWindow(g, s, feats, shape_descriptor(g, s), cls, last), None


def ml_anomaly(win: LiveWindow) -> dict[str, Any] | None:
    p = promoted("anomaly_iforest")
    if p is None:
        return None
    version, m = p
    score = float(m.score(win.features[None])[0])
    pct = float(m.percentile(np.array([score]))[0])
    return {"model": "anomaly_iforest", "version": version, "score": round(score, 5), "percentile": round(pct, 4),
            "threshold": round(m.threshold, 5), "alert": score >= m.threshold,
            "attribution": m.attribute(win.features) if score >= m.threshold or pct >= 0.95 else []}


def lane_deviation(lat: float, lon: float, cog: float | None) -> dict[str, Any] | None:
    if cog is None:
        return {"available": False, "reason": "no course over ground"}
    for name in LANE_MODELS:
        p = promoted(name)
        if p is None:
            continue
        version, lm = p
        dev = float(lm.deviation_km(np.array([lat]), np.array([lon]), np.array([cog]))[0])
        if math.isnan(dev):
            continue
        return {"available": True, "model": name, "version": version, "deviation_km": round(dev, 3),
                "percentile": round(float(lm.percentile(np.array([dev]))[0]), 4)}
    return {"available": False, "reason": "outside the coverage of all promoted lane models"}


def similar(win: LiveWindow, mmsi: int, k: int = 10) -> dict[str, Any] | None:
    p = promoted("similarity_hnsw")
    if p is None:
        return None
    version, sim = p
    emb = sim.embed(win.features[None], win.shape[None])[0]
    res = sim.query(win.vessel_class, emb, k=k, exclude_mmsi=mmsi)
    if res is None:
        return {"model": "similarity_hnsw", "version": version, "cohort": win.vessel_class, "neighbours": [],
                "reason": f"no reference cohort for class '{win.vessel_class}'"}
    labels, dist = res
    meta = sim.meta[win.vessel_class]
    out = []
    for lab, d in zip(labels, dist, strict=True):
        r = meta.iloc[int(lab)]
        out.append({"mmsi": int(r["mmsi"]), "source": str(r["source"]), "start": pd.Timestamp(r["start"]).isoformat(),
                    "end": pd.Timestamp(r["end"]).isoformat(), "distance": round(float(d), 4),
                    "lat": round(float(r["lat"]), 4), "lon": round(float(r["lon"]), 4),
                    "most_similar_features": sim.explain(win.features, np.asarray(r["_x"]))})
    mean_d = float(dist.mean()) if len(dist) else float("nan")
    return {"model": "similarity_hnsw", "version": version, "cohort": win.vessel_class, "neighbours": out,
            "mean_distance": round(mean_d, 4), "rarity_percentile": sim.rarity_percentile(win.vessel_class, mean_d)}


def risk(win: LiveWindow | None, reason: str | None, anomalies: list[dict[str, Any]], mmsi: int
         ) -> dict[str, Any]:
    p = promoted("risk_fusion")
    thresholds = p[1] if p else {"warning": 0.4, "critical": 0.75}
    signals = [rules_signal(anomalies)]
    versions: dict[str, str] = {"risk_fusion": p[0]} if p else {}
    if win is None:
        for name in ("ml_anomaly", "lane_deviation", "behavioural_rarity"):
            signals.append(Signal(name, None, unavailable_reason=reason))
    else:
        ml = ml_anomaly(win)
        signals.append(Signal("ml_anomaly", ramp(ml["percentile"]), ml) if ml else
                       Signal("ml_anomaly", None, unavailable_reason="no promoted anomaly model"))
        if ml:
            versions["anomaly_iforest"] = ml["version"]
        lane = lane_deviation(win.last["lat"], win.last["lon"], win.last["cog"])
        if lane and lane.get("available"):
            signals.append(Signal("lane_deviation", ramp(lane["percentile"]), lane))
            versions[lane["model"]] = lane["version"]
        else:
            signals.append(Signal("lane_deviation", None, unavailable_reason=(lane or {}).get("reason")))
        sim = similar(win, mmsi, k=10)
        if sim and sim.get("rarity_percentile") is not None:
            signals.append(Signal("behavioural_rarity", ramp(sim["rarity_percentile"]),
                                  {k: sim[k] for k in ("cohort", "mean_distance", "rarity_percentile")}))
            versions["similarity_hnsw"] = sim["version"]
        else:
            signals.append(Signal("behavioural_rarity", None, unavailable_reason=(sim or {}).get(
                "reason", "no promoted similarity model")))
    out = fuse(signals, thresholds)
    out["model_versions"] = versions
    out["window"] = None if win is None else {"end": win.last["t"], "minutes": WINDOW_STEPS}
    return out


def predict_ml(win: LiveWindow, method: str) -> dict[str, Any] | None:
    """Prediction at the model horizons with calibrated uncertainty radii; None if not servable."""
    g, s = win.grid, win.start
    li = len(g.lat) - 1
    if np.isnan(g.sog[li]) or np.isnan(g.cog[li]):
        return None
    x, y = local_km(g.lat[s:], g.lon[s:], g.lat[li], g.lon[li])
    cog = np.radians(np.nan_to_num(g.cog[s:]))
    X = np.c_[x, y, np.nan_to_num(g.sog[s:]) / 20, np.sin(cog), np.cos(cog), g.obs[s:]][None].astype(np.float32)
    last = np.array([[g.lat[li], g.lon[li], g.sog[li], g.cog[li]]])
    name = {"kalman": "trajectory_kalman", "lstm": "trajectory_lstm", "transformer": "trajectory_transformer"}[method]
    p = promoted(name)
    if p is None:
        return None
    version, model = p
    if method == "kalman":
        disp = kalman_cv(X, model["q"], model["r"])[0]
        quant = model["quantiles"]
    else:
        disp = model.predict(X, last)[0]
        quant = model.calib_err_quantiles
    lat0, lon0 = float(g.lat[li]), float(g.lon[li])
    t_last = g.time(li)
    pts = []
    for i, h in enumerate(HORIZONS_MIN):
        dlat = disp[i, 1] / 111.195
        dlon = disp[i, 0] / (111.195 * math.cos(math.radians(lat0)))
        q50, q90 = quant[str(h)]
        pts.append({"t": (t_last + timedelta(minutes=h)).isoformat(), "minutes_ahead": float(h),
                    "lat": round(lat0 + dlat, 6), "lon": round(((lon0 + dlon + 540) % 360) - 180, 6),
                    "radius_nm": round(q90, 3), "radius_p50_nm": round(q50, 3)})
    dr = dead_reckoning(last)[0]
    return {"method": name, "version": version, "points": pts,
            "uncertainty_model": "calibration-split error quantiles per horizon (radius = p90, radius_p50_nm = p50)",
            "dead_reckoning_disagreement_nm": round(float(np.linalg.norm(disp[-1] - dr[-1]) / 1.852), 3)}


def model_summary() -> list[dict[str, Any]]:
    return registry.list_models()


__all__ = ["FEATURES", "LiveWindow", "lane_deviation", "live_window", "ml_anomaly", "model_summary", "predict_ml",
           "promoted", "risk", "similar"]
