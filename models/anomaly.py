"""Isolation Forest on engineered 30-minute window features.

* Score = ``-score_samples`` (higher = more anomalous).
* The alert threshold is the calibration-split quantile matching the target alert rate
  (default 1 % of windows); scores are reported as calibration percentiles.
* Attribution: for each feature, how much the score drops when that feature is replaced
  by its training median (a simple occlusion explanation, reported with the feature's
  value and training percentile), so every model alert says *why*.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import joblib
import numpy as np
from sklearn.ensemble import IsolationForest
from sklearn.preprocessing import StandardScaler

ALGORITHM = "sklearn.IsolationForest(n_estimators=300) on standardised window features"


@dataclass
class AnomalyModel:
    scaler: StandardScaler
    forest: IsolationForest
    features: list[str]
    threshold: float
    calib_quantiles: np.ndarray        # 1001 quantiles of calibration scores
    train_median: np.ndarray
    train_quantiles: np.ndarray        # (101, n_features)
    alert_rate: float

    def score(self, X: np.ndarray) -> np.ndarray:
        return -self.forest.score_samples(self.scaler.transform(X))

    def percentile(self, scores: np.ndarray) -> np.ndarray:
        return np.interp(scores, self.calib_quantiles, np.linspace(0, 1, len(self.calib_quantiles)))

    def feature_percentile(self, j: int, value: float) -> float:
        return float(np.interp(value, self.train_quantiles[:, j], np.linspace(0, 1, 101)))

    def attribute(self, x: np.ndarray, top: int = 5) -> list[dict[str, Any]]:
        base = float(self.score(x[None, :])[0])
        occluded = np.repeat(x[None, :], len(self.features), axis=0)
        occluded[np.arange(len(self.features)), np.arange(len(self.features))] = self.train_median
        drops = base - self.score(occluded)
        order = np.argsort(-drops)
        out = []
        for j in order[:top]:
            if drops[j] <= 0:
                break
            out.append({"feature": self.features[j], "value": round(float(x[j]), 3),
                        "training_percentile": round(self.feature_percentile(j, float(x[j])), 3),
                        "score_drop_if_typical": round(float(drops[j]), 4)})
        return out

    def save(self, path: Path) -> None:
        joblib.dump(self, path / "model.joblib")

    @staticmethod
    def load(path: Path) -> AnomalyModel:
        model: AnomalyModel = joblib.load(path / "model.joblib")
        return model


def train_anomaly(X_train: np.ndarray, X_calib: np.ndarray, features: list[str], alert_rate: float = 0.01,
                  seed: int = 7) -> AnomalyModel:
    scaler = StandardScaler().fit(X_train)
    forest = IsolationForest(n_estimators=300, max_samples=min(4096, len(X_train)), contamination="auto",
                             random_state=seed, n_jobs=-1).fit(scaler.transform(X_train))
    model = AnomalyModel(scaler, forest, features, 0.0, np.zeros(1001), np.median(X_train, axis=0),
                         np.quantile(X_train, np.linspace(0, 1, 101), axis=0), alert_rate)
    calib = model.score(X_calib)
    model.calib_quantiles = np.quantile(calib, np.linspace(0, 1, 1001))
    model.threshold = float(np.quantile(calib, 1 - alert_rate))
    return model
