"""Phase 7 ML components on small synthetic inputs (fast; no external data)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from analytics.geo import destination
from models import registry
from models.anomaly import train_anomaly
from models.data import (
    FEATURES,
    HORIZONS_MIN,
    WINDOW_STEPS,
    Split,
    build_pred,
    build_windows,
    thin_like_live,
    to_grid,
)
from models.lanes import train_lanes
from models.predictor import dead_reckoning, errors_nm, kalman_cv, train_learned
from models.reference import Ports
from models.risk import Signal, calibrate_thresholds, fuse, ramp, rules_signal
from models.similarity import build_index
from models.synthetic import inject

T0 = datetime(2026, 10, 30, tzinfo=UTC)


class FakeCoast:
    def distance_km(self, lat: float, lon: float) -> np.ndarray:
        return np.array([10.0])


def track_df(mmsi: int, minutes: int, sog: float = 10.0, cog: float = 90.0, every_s: int = 60,
             lat: float = 56.0, lon: float = 11.0, cls: str = "cargo", t0: datetime = T0) -> pd.DataFrame:
    rows = []
    for i in range(0, minutes * 60, every_s):
        la, lo = destination(lat, lon, cog, sog * i / 3600)
        rows.append({"t": t0 + timedelta(seconds=i), "mmsi": mmsi, "lat": la, "lon": lo, "sog": sog, "cog": cog,
                     "nav": 0, "vessel_class": cls, "length": 150.0, "source": "test"})
    return pd.DataFrame(rows)


# -- registry ---------------------------------------------------------------------------------
def test_registry_gate_blocks_promotion(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "ARTIFACTS", tmp_path / "models")
    monkeypatch.setattr(registry, "CARD_DOCS", tmp_path / "cards")

    def card(passed: bool) -> registry.ModelCard:
        return registry.ModelCard(name="m", version=registry.new_version() + ("a" if passed else "b"), task="t",
                                  algorithm="a", created_at="now", features=["f"], data={}, metrics={"x": 1},
                                  baseline={"name": "b"}, gate=registry.Gate("x", "beat b", 1.0, 2.0, passed))
    bad, good = card(False), card(True)
    registry.save_card(bad)
    registry.save_card(good)
    with pytest.raises(registry.PromotionRefused, match="did not beat its baseline"):
        registry.promote("m", bad.version)
    assert registry.promoted_version("m") is None
    registry.promote("m", good.version)
    assert registry.promoted_version("m") == good.version
    assert (tmp_path / "cards" / "m.md").read_text(encoding="utf-8").startswith("# Model card: m")
    forced = registry.promote("m", bad.version, force=True)
    assert forced.forced and "(forced)" in registry.load_card("m", bad.version).markdown()
    assert {m["version"] for m in registry.list_models()} == {bad.version, good.version}


# -- data ------------------------------------------------------------------------------------
def test_split_must_be_chronological() -> None:
    d = lambda h: T0 + timedelta(hours=h)  # noqa: E731
    Split((d(0), d(1)), (d(1), d(2)), (d(2), d(3)))
    with pytest.raises(ValueError):
        Split((d(0), d(2)), (d(1), d(3)), (d(3), d(4)))


def test_thinning_matches_target_interval() -> None:
    t = np.arange(0, 6 * 3600, 10)
    keep = thin_like_live(t, np.random.default_rng(1), median_s=200)
    gaps = np.diff(t[keep])
    assert 150 < np.median(gaps) < 260 and gaps.min() >= 20


def test_grid_never_bridges_long_gaps() -> None:
    a = track_df(1, 30)
    b = track_df(1, 30, t0=T0 + timedelta(minutes=60))
    g = to_grid(pd.concat([a, b]))
    assert g is not None
    assert g.obs[:30].all() and not g.obs[35:55].any() and g.obs[65:].all()


def test_windows_and_prediction_respect_split_boundaries() -> None:
    df = track_df(1, 6 * 60, cog=0.0)  # a meridian is straight in the local frame
    g = to_grid(df)
    assert g is not None
    d = lambda h: T0 + timedelta(hours=h)  # noqa: E731
    split = Split((d(0), d(2)), (d(2), d(4)), (d(4), d(6)))
    ws = build_windows([g], split, FakeCoast(), Ports(np.array([56.0]), np.array([10.0])))  # type: ignore[arg-type]
    assert len(ws.X) and set(ws.meta["split"]) == {"train", "calib", "test"}
    for r in ws.meta.itertuples():
        assert split.name_of(r.start) == split.name_of(r.end) == r.split
    pr = build_pred([g], split)
    assert len(pr.X) and pr.X.shape[1:] == (WINDOW_STEPS, 6) and pr.Y.shape[1:] == (len(HORIZONS_MIN), 2)
    # constant velocity track: dead reckoning is (almost) exact
    assert errors_nm(dead_reckoning(pr.last), pr.Y).max() < 0.05


# -- anomaly ----------------------------------------------------------------------------------
def test_isolation_forest_threshold_and_attribution() -> None:
    rng = np.random.default_rng(0)
    Xtr = rng.normal(size=(3000, len(FEATURES))).astype(np.float32)
    Xca = rng.normal(size=(2000, len(FEATURES))).astype(np.float32)
    m = train_anomaly(Xtr, Xca, FEATURES, alert_rate=0.01)
    assert 0.005 <= float((m.score(Xca) >= m.threshold).mean()) <= 0.02
    odd = np.zeros(len(FEATURES), np.float32)
    # Isolation Forest isolates multi-feature deviations; a lone extreme feature among 26 is weak.
    extreme = ("sog_mean", "sog_max", "accel_abs_mean", "accel_abs_max", "turn_abs_mean", "turn_abs_max")
    for f in extreme:
        odd[FEATURES.index(f)] = 6.0
    assert m.score(odd[None])[0] > m.threshold
    top = m.attribute(odd)
    assert top[0]["feature"] in extreme and top[0]["training_percentile"] == 1.0


def test_synthetic_speed_spike_changes_features() -> None:
    g = to_grid(track_df(1, 90))
    assert g is not None
    s = 20
    spiked = inject(g, s, "speed_spike", np.random.default_rng(1))
    assert spiked.meta["synthetic"] is True and np.nanmax(spiked.sog[s:s + WINDOW_STEPS]) >= 30
    assert np.nanmax(g.sog[s:s + WINDOW_STEPS]) == 10  # original untouched


# -- lanes ------------------------------------------------------------------------------------
def test_lanes_separate_directions_and_flag_wrong_way() -> None:
    rng = np.random.default_rng(2)
    n = 2000
    lat = np.r_[rng.uniform(55.0, 55.5, n), rng.uniform(55.0, 55.5, n)]
    lon = np.r_[np.full(n, 11.0), np.full(n, 11.05)] + rng.normal(0, 0.002, 2 * n)
    cog = np.r_[np.full(n, 0.0), np.full(n, 180.0)] + rng.normal(0, 3, 2 * n)
    cls = np.full(2 * n, "cargo")
    lm = train_lanes(lat, lon, cog % 360, cls, (lat[::10], lon[::10], cog[::10] % 360), min_cluster_size=30)
    assert len(lm.lanes) >= 2
    dirs = sorted(round(ln["direction_deg"]) % 360 for ln in lm.lanes)
    assert any(d < 20 or d > 340 for d in dirs) and any(160 < d < 200 for d in dirs)
    normal = lm.deviation_km(np.array([55.2]), np.array([11.0]), np.array([0.0]))
    wrong = lm.deviation_km(np.array([55.2]), np.array([11.0]), np.array([180.0]))
    outside = lm.deviation_km(np.array([50.0]), np.array([0.0]), np.array([0.0]))
    assert normal[0] < 0.5 < wrong[0] and np.isnan(outside[0])
    assert lm.geojson()["features"]


# -- prediction ---------------------------------------------------------------------------------
def test_kalman_handles_noise_and_learned_model_trains() -> None:
    rng = np.random.default_rng(3)
    n = 400
    t = np.arange(WINDOW_STEPS, dtype=np.float32)
    vx = rng.uniform(0.1, 0.4, n).astype(np.float32)
    X = np.zeros((n, WINDOW_STEPS, 6), np.float32)
    X[:, :, 0] = (t[None, :] - (WINDOW_STEPS - 1)) * vx[:, None] + rng.normal(0, 0.05, (n, WINDOW_STEPS))
    X[:, :, 4] = 1.0
    X[:, :, 5] = 1.0
    H = np.asarray(HORIZONS_MIN, np.float32)
    Y = np.stack([vx[:, None] * H[None, :], np.zeros((n, len(H)))], axis=-1).astype(np.float32)
    # dead reckoning with a 20 deg wrong course vs the filter that sees the positions
    last = np.c_[np.zeros(n), np.zeros(n), vx * 60 / 1.852, np.full(n, 110.0)]
    assert errors_nm(kalman_cv(X, 1e-4, 1e-2), Y).mean() < errors_nm(dead_reckoning(last), Y).mean()
    model, info = train_learned("lstm", X, last, Y, X[:100], last[:100], Y[:100], epochs=2, log=lambda m: None)
    assert model.predict(X[:5], last[:5]).shape == (5, len(H), 2) and len(info["history"]) >= 1
    assert set(model.calib_err_quantiles) == {str(h) for h in HORIZONS_MIN}


# -- similarity ---------------------------------------------------------------------------------
def test_similarity_cohorts_and_exclusion() -> None:
    rng = np.random.default_rng(4)
    n = 200
    X = rng.normal(size=(2 * n, len(FEATURES))).astype(np.float32)
    X[n:, FEATURES.index("sog_mean")] += 8  # second behaviour mode
    shapes = rng.normal(size=(2 * n, 24)).astype(np.float32) * 0.1
    meta = pd.DataFrame({"mmsi": np.arange(2 * n) // 4, "vessel_class": ["cargo"] * (2 * n),
                         "start": [T0] * (2 * n), "end": [T0] * (2 * n), "source": "test"})
    sim = build_index(X, shapes, meta, X)
    q = sim.embed(X[n + 1:n + 2], shapes[n + 1:n + 2])[0]
    res = sim.query("cargo", q, k=10, exclude_mmsi=int(meta.at[n + 1, "mmsi"]))
    assert res is not None
    labels, _ = res
    assert (labels >= n).mean() >= 0.8  # neighbours from the same behaviour mode
    assert int(meta.at[n + 1, "mmsi"]) not in set(meta["mmsi"].to_numpy()[labels])
    assert sim.query("tanker", q) is None  # never crosses cohorts


# -- risk ----------------------------------------------------------------------------------------
def test_risk_fusion_contributions_and_levels() -> None:
    th = {"warning": 0.4, "critical": 0.75}
    calm = fuse([Signal("rules", 0.0), Signal("ml_anomaly", 0.1),
                 Signal("lane_deviation", None, unavailable_reason="outside lane coverage")], th)
    assert calm["level"] == "NOMINAL"
    assert any(c["signal"] == "lane_deviation" and c["available"] is False and c["reason"] for c in calm["contributions"])
    hot = fuse([rules_signal([{"id": 1, "type": "ais_gap", "severity": "high"}]), Signal("ml_anomaly", 1.0),
                Signal("behavioural_rarity", 0.5)], th)
    assert hot["level"] == "CRITICAL" and 0.95 < hot["risk_score"] <= 1.0
    assert sum(c["contribution"] for c in hot["contributions"]) == pytest.approx(hot["risk_score"], abs=1e-3)
    assert hot["contributions"][0]["signal"] == "rules"
    assert ramp(0.94) == 0.0 and ramp(0.999) == 1.0 and ramp(None) is None
    assert calibrate_thresholds(np.array([0.1] * 100)) == {"warning": 0.4, "critical": 0.75}
