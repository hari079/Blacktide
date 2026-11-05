"""Fused risk score 0-1 with NOMINAL / WARNING / CRITICAL and itemised contributions.

Signals (each mapped to 0-1 with its provenance):

* ``rules``: strongest open rule-based anomaly in the last 24 h (Phase 6), by severity.
* ``ml_anomaly``: Isolation-Forest calibration percentile, ramped from p95 (0) to p99.9 (1).
* ``lane_deviation``: lane-deviation percentile, same ramp; absent outside lane coverage.
* ``behavioural_rarity``: kNN-distance percentile within the class cohort, same ramp.

Fusion is a weighted noisy-OR, ``risk = 1 - prod(1 - w_i * s_i)``, so any single strong
signal can raise risk but weak signals do not add up to a false alarm. Each signal's
contribution is its share of ``sum(w_i * s_i)`` times the fused risk. Missing signals are
listed as unavailable with the reason, never imputed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

WEIGHTS = {"rules": 1.0, "ml_anomaly": 0.6, "lane_deviation": 0.5, "behavioural_rarity": 0.4}
SEVERITY = {"info": 0.1, "low": 0.3, "medium": 0.6, "high": 0.9, "critical": 1.0}
METHOD = "noisy-OR fusion v1"


def ramp(p: float | None, lo: float = 0.95, hi: float = 0.999) -> float | None:
    if p is None or np.isnan(p):
        return None
    return float(np.clip((p - lo) / (hi - lo), 0.0, 1.0))


@dataclass
class Signal:
    name: str
    value: float | None
    evidence: dict[str, Any] = field(default_factory=dict)
    unavailable_reason: str | None = None


def fuse(signals: list[Signal], thresholds: dict[str, float]) -> dict[str, Any]:
    terms = []
    for s in signals:
        if s.value is None:
            continue
        terms.append((s, WEIGHTS[s.name] * s.value))
    risk = 1.0 - float(np.prod([1 - t for _, t in terms])) if terms else 0.0
    total = sum(t for _, t in terms)
    contributions = []
    for s in signals:
        if s.value is None:
            contributions.append({"signal": s.name, "available": False, "reason": s.unavailable_reason,
                                  "weight": WEIGHTS[s.name], "contribution": 0.0})
            continue
        t = WEIGHTS[s.name] * s.value
        contributions.append({"signal": s.name, "available": True, "value": round(s.value, 4),
                              "weight": WEIGHTS[s.name],
                              "contribution": round(risk * t / total, 4) if total > 0 else 0.0,
                              "evidence": s.evidence})
    level = "CRITICAL" if risk >= thresholds["critical"] else "WARNING" if risk >= thresholds["warning"] \
        else "NOMINAL"
    return {"risk_score": round(risk, 4), "level": level, "method": METHOD, "thresholds": thresholds,
            "contributions": sorted(contributions, key=lambda c: -c["contribution"])}


def calibrate_thresholds(calib_risks: np.ndarray) -> dict[str, float]:
    """WARNING/CRITICAL at the calibration p95/p99 of fused risk, but never below 0.4 / 0.75."""
    if len(calib_risks) == 0:
        return {"warning": 0.4, "critical": 0.75}
    return {"warning": round(max(0.4, float(np.quantile(calib_risks, 0.95))), 4),
            "critical": round(max(0.75, float(np.quantile(calib_risks, 0.99))), 4)}


def rules_signal(anomalies: list[dict[str, Any]]) -> Signal:
    if not anomalies:
        return Signal("rules", 0.0, {"open_anomalies_24h": 0})
    top = max(anomalies, key=lambda a: SEVERITY.get(a["severity"], 0))
    return Signal("rules", SEVERITY.get(top["severity"], 0.0), {
        "open_anomalies_24h": len(anomalies),
        "strongest": {k: top[k] for k in ("id", "type", "severity") if k in top},
        "anomaly_ids": [a["id"] for a in anomalies][:20]})
