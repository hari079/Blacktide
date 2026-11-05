"""Behavioural similarity: fixed-length window embeddings in an HNSW index, gated by vessel class.

Embedding (NaviSight-inspired, reimplemented): standardised behaviour features (speed,
acceleration, jerk, turn statistics, straightness, gyration, speed mismatch; no location
or time) + a heading-aligned, scale-normalised track shape and speed profile. Neighbours
are searched only within the same vessel-class cohort. "Rarity" is the mean distance to
the k nearest neighbours, expressed as a calibration-split percentile.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import hnswlib
import joblib
import numpy as np
import pandas as pd
from sklearn.preprocessing import StandardScaler

from models.data import BEHAVIOUR, FEATURES

BEH_IDX = [FEATURES.index(f) for f in BEHAVIOUR]
SHAPE_WEIGHT = 0.7
K = 10


@dataclass
class SimilarityIndex:
    scaler: StandardScaler
    cohorts: dict[str, Any]           # class -> hnswlib.Index (not pickled; rebuilt from vectors)
    vectors: dict[str, np.ndarray]
    meta: dict[str, pd.DataFrame]
    calib_rarity: dict[str, np.ndarray]

    def embed(self, X: np.ndarray, shapes: np.ndarray) -> np.ndarray:
        beh = self.scaler.transform(X[:, BEH_IDX])
        v = np.c_[np.clip(beh, -6, 6), SHAPE_WEIGHT * shapes * 3]
        return (v / np.maximum(np.linalg.norm(v, axis=1, keepdims=True), 1e-6)).astype(np.float32)

    def query(self, cohort: str, emb: np.ndarray, k: int = K, exclude_mmsi: int | None = None
              ) -> tuple[np.ndarray, np.ndarray] | None:
        idx = self.cohorts.get(cohort)
        if idx is None or idx.get_current_count() == 0:
            return None
        kk = min(k + 15, idx.get_current_count())
        labels, dist = idx.knn_query(emb[None, :], k=kk)
        labels, dist = labels[0], np.sqrt(dist[0])
        if exclude_mmsi is not None:
            keep = self.meta[cohort]["mmsi"].to_numpy()[labels] != exclude_mmsi
            labels, dist = labels[keep], dist[keep]
        return labels[:k], dist[:k]

    def rarity_percentile(self, cohort: str, mean_dist: float) -> float | None:
        q = self.calib_rarity.get(cohort)
        if q is None:
            return None
        return float(np.interp(mean_dist, q, np.linspace(0, 1, len(q))))

    def explain(self, x: np.ndarray, other: np.ndarray, top: int = 3) -> list[dict[str, Any]]:
        a = self.scaler.transform(x[None, BEH_IDX])[0]
        b = self.scaler.transform(other[None, BEH_IDX])[0]
        order = np.argsort(np.abs(a - b))
        return [{"feature": BEHAVIOUR[j], "this": round(float(x[BEH_IDX[j]]), 3),
                 "neighbour": round(float(other[BEH_IDX[j]]), 3)} for j in order[:top]]

    # -- persistence (hnswlib indexes are saved natively) ------------------------------------
    def save(self, path: Path) -> None:
        for c, idx in self.cohorts.items():
            idx.save_index(str(path / f"hnsw_{c}.bin"))
        joblib.dump({"scaler": self.scaler, "vectors": self.vectors, "meta": self.meta,
                     "calib_rarity": self.calib_rarity}, path / "similarity.joblib")

    @staticmethod
    def load(path: Path) -> SimilarityIndex:
        d = joblib.load(path / "similarity.joblib")
        cohorts = {}
        for c, vec in d["vectors"].items():
            idx = hnswlib.Index(space="l2", dim=vec.shape[1])
            idx.load_index(str(path / f"hnsw_{c}.bin"), max_elements=len(vec))
            idx.set_ef(64)
            cohorts[c] = idx
        return SimilarityIndex(d["scaler"], cohorts, d["vectors"], d["meta"], d["calib_rarity"])


def build_index(X_ref: np.ndarray, shapes_ref: np.ndarray, meta_ref: pd.DataFrame, X_fit: np.ndarray,
                scaler: StandardScaler | None = None, min_cohort: int = 50) -> SimilarityIndex:
    scaler = scaler or StandardScaler().fit(X_fit[:, BEH_IDX])
    sim = SimilarityIndex(scaler, {}, {}, {}, {})
    emb = sim.embed(X_ref, shapes_ref)
    meta_ref = meta_ref.reset_index(drop=True)
    for cohort, rows in meta_ref.groupby("vessel_class").groups.items():
        rows = np.asarray(list(rows))
        if len(rows) < min_cohort:
            continue
        vec = emb[rows]
        idx = hnswlib.Index(space="l2", dim=vec.shape[1])
        idx.init_index(max_elements=len(vec), ef_construction=200, M=16, random_seed=7)
        idx.add_items(vec, np.arange(len(vec)))
        idx.set_ef(64)
        sim.cohorts[str(cohort)] = idx
        sim.vectors[str(cohort)] = vec
        sim.meta[str(cohort)] = meta_ref.iloc[rows].reset_index(drop=True).assign(_x=list(X_ref[rows]))
    return sim


def calibrate_rarity(sim: SimilarityIndex, X: np.ndarray, shapes: np.ndarray, meta: pd.DataFrame) -> None:
    emb = sim.embed(X, shapes)
    meta = meta.reset_index(drop=True)
    for cohort in sim.cohorts:
        rows = np.flatnonzero(meta["vessel_class"].to_numpy() == cohort)
        dists = []
        for i in rows:
            r = sim.query(cohort, emb[i], exclude_mmsi=int(meta.at[i, "mmsi"]))
            if r is not None and len(r[1]):
                dists.append(float(r[1].mean()))
        if dists:
            sim.calib_rarity[cohort] = np.quantile(dists, np.linspace(0, 1, 1001))


def mean_knn_distance(sim: SimilarityIndex, X: np.ndarray, shapes: np.ndarray, meta: pd.DataFrame) -> np.ndarray:
    emb = sim.embed(X, shapes)
    out = np.full(len(X), np.nan)
    meta = meta.reset_index(drop=True)
    for i in range(len(X)):
        r = sim.query(str(meta.at[i, "vessel_class"]), emb[i], exclude_mmsi=int(meta.at[i, "mmsi"]))
        if r is not None and len(r[1]):
            out[i] = float(r[1].mean())
    return out
