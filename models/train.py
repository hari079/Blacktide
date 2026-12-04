"""Train, evaluate and (if they beat their baselines) promote all Phase 7 models.

    python -m models.train --train 2026-10-30 --calib 2026-10-31 --test 2026-11-01 [--live-lanes]
    python -m models.train --train 2026-10-01:2026-10-21 --calib 2026-10-22:2026-10-24 --test 2026-10-25:2026-10-28 --only trajectory

Every model gets a card (artifacts/models/<name>/<version>/card.md) with data, chronological
split, test metrics, the baseline it was compared with, the promotion gate and limitations.
"""

from __future__ import annotations

import argparse
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, roc_auc_score

from analytics import detectors as det
from analytics.baselines import BaselineSet
from analytics.geo import haversine_nm
from analytics.trajectory import Fix
from models import registry
from models.anomaly import ALGORITHM as IF_ALGO
from models.anomaly import train_anomaly
from models.data import (
    FEATURES,
    HORIZONS_MIN,
    WINDOW_STEPS,
    Grid,
    Split,
    WindowSet,
    build_pred,
    build_windows,
    grids,
    load_db,
    load_dma,
    shape_descriptor,
    window_features,
)
from models.lanes import nearest_any_km, train_lanes
from models.predictor import (
    dead_reckoning,
    errors_nm,
    kalman_cv,
    metrics,
    train_learned,
    tune_kalman,
)
from models.reference import Ports, coast
from models.risk import Signal, calibrate_thresholds, fuse, ramp
from models.similarity import build_index, calibrate_rarity, mean_knn_distance
from models.synthetic import SCENARIOS, inject

LIVE_MEDIAN_S = 200.0
DSN_DEFAULT = "postgresql://ship@127.0.0.1:5433/ship"


def log(msg: str) -> None:
    print(f"[{datetime.now(UTC):%H:%M:%S}] {msg}", flush=True)


def days_of(spec: str) -> list[str]:
    """``2026-10-01`` or an inclusive range ``2026-10-01:2026-10-14``."""
    first, _, last = spec.partition(":")
    start = datetime.fromisoformat(first).date()
    end = datetime.fromisoformat(last or first).date()
    if end < start:
        raise ValueError(f"day range ends before it starts: {spec}")
    return [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]


def day_range(spec: str) -> tuple[datetime, datetime]:
    days = days_of(spec)
    start = datetime.fromisoformat(days[0]).replace(tzinfo=UTC)
    return start, datetime.fromisoformat(days[-1]).replace(tzinfo=UTC) + timedelta(days=1)


# -- synthetic validation set ------------------------------------------------------------------
def synthetic_windows(test_grids: dict[tuple[int, str], Grid], ws: WindowSet, coast_: Any, ports: Ports,
                      per_scenario: int, seed: int = 11) -> tuple[np.ndarray, np.ndarray, pd.DataFrame, list[Grid]]:
    rng = np.random.default_rng(seed)
    meta = ws.meta.reset_index(drop=True)
    moving = np.flatnonzero((meta["sog"] >= 5).to_numpy())
    feats, shapes, rows, gs = [], [], [], []
    for name in SCENARIOS:
        pick = rng.choice(moving, min(per_scenario, len(moving)), replace=False)
        for i in pick:
            m = meta.iloc[i]
            gr = test_grids[(int(m["mmsi"]), str(m["source"]))]
            s = int(m["grid_start"])
            g = inject(gr, s, name, rng)
            feats.append(window_features(g, s, coast_, ports))
            shapes.append(shape_descriptor(g, s))
            rows.append({**m.to_dict(), "scenario": name, "synthetic": True})
            gs.append(g)
    return np.asarray(feats), np.asarray(shapes), pd.DataFrame(rows), gs


def window_fixes(gr: Grid, s: int) -> list[Fix]:
    out = []
    for i in range(s, s + WINDOW_STEPS):
        if gr.obs[i]:
            out.append(Fix(t=gr.time(i), lat=float(gr.lat[i]), lon=float(gr.lon[i]),
                           sog=None if np.isnan(gr.sog[i]) else float(gr.sog[i]),
                           cog=None if np.isnan(gr.cog[i]) else float(gr.cog[i]), nav_status=0))
    # mark ingest-style jumps (> 60 kn implied) so the jump rule sees them
    marked = []
    for k, f in enumerate(out):
        jump = False
        if k:
            p = out[k - 1]
            dt_h = max((f.t - p.t).total_seconds(), 1) / 3600
            jump = haversine_nm(p.lat, p.lon, f.lat, f.lon) / dt_h > 60
        marked.append(Fix(t=f.t, lat=f.lat, lon=f.lon, sog=f.sog, cog=f.cog, nav_status=0, suspect_jump=jump))
    return marked


def rule_flags(windows: list[tuple[Grid, int]], baselines: BaselineSet) -> np.ndarray:
    """Phase 6 rule detectors applied to each 30-min window: 1 if any finding."""
    flags = np.zeros(len(windows))
    for i, (gr, s) in enumerate(windows):
        ctx = det.VesselContext(mmsi=gr.mmsi, vessel_class=gr.vessel_class, area=None, fixes=window_fixes(gr, s))
        found = []
        for f, _ in (det.detect_position_jumps(ctx), det.detect_speed(ctx, baselines),
                     det.detect_sudden_speed_change(ctx), det.detect_course(ctx, baselines)):
            found += f
        flags[i] = 1.0 if found else 0.0
    return flags


def training_baselines(ws: WindowSet) -> BaselineSet:
    """Phase 6 style baselines (per class) from training windows, for the rule comparison."""
    rows = []
    meta = ws.meta
    sog_i, turn_i = FEATURES.index("sog_max"), FEATURES.index("turn_abs_mean")
    for cls, idx in meta.groupby("vessel_class").groups.items():
        idx = np.asarray(list(idx))
        sog = ws.X[idx, sog_i]
        sog = sog[sog >= 1]
        turns = ws.X[idx, turn_i] * 60 / 30  # rough sharp-turn-rate proxy per hour
        for metric, vals in (("sog_underway_knots", sog), ("sharp_turns_per_hour", turns)):
            if len(vals):
                q = np.quantile(vals, [0.5, 0.9, 0.95, 0.99, 0.999])
                rows.append({"metric": metric, "vessel_class": cls, "area": "all", "n": len(vals),
                             "vessels": int(meta.loc[idx, "mmsi"].nunique()), "p50": q[0], "p90": q[1],
                             "p95": q[2], "p99": q[3], "p999": q[4], "computed_at": "training"})
    return BaselineSet(rows)


def classification_metrics(y: np.ndarray, score: np.ndarray, pred: np.ndarray) -> dict[str, float]:
    tp = float(((pred == 1) & (y == 1)).sum())
    fp = float(((pred == 1) & (y == 0)).sum())
    fn = float(((pred == 0) & (y == 1)).sum())
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    return {"auroc": round(float(roc_auc_score(y, score)), 4), "auprc": round(float(average_precision_score(y, score)), 4),
            "precision": round(prec, 4), "recall": round(rec, 4),
            "f1": round(2 * prec * rec / (prec + rec), 4) if prec + rec else 0.0,
            "false_positive_rate": round(fp / max(1.0, float((y == 0).sum())), 4)}


# -- lanes ------------------------------------------------------------------------------------
def moving_fixes(gs: list[Grid], every: int = 2) -> tuple[np.ndarray, ...]:
    la, lo, co, cl = [], [], [], []
    for g in gs:
        m = g.obs & (np.nan_to_num(g.sog) >= 3) & ~np.isnan(g.cog)
        idx = np.flatnonzero(m)[::every]
        la.append(g.lat[idx]); lo.append(g.lon[idx]); co.append(g.cog[idx])  # noqa: E702
        cl.append(np.full(len(idx), g.vessel_class))
    return tuple(np.concatenate(x) if x else np.zeros(0) for x in (la, lo, co, cl))

def train_and_card_lanes(name: str, tr: list[Grid], ca: list[Grid], te: list[Grid], info: dict[str, Any],
                         results: dict[str, Any]) -> None:
    log(f"training lanes '{name}'")
    lat, lon, cog, cls = moving_fixes(tr)
    clat, clon, ccog, _ = moving_fixes(ca, every=5)
    lm = train_lanes(lat, lon, cog, cls, (clat, clon, ccog))
    tlat, tlon, tcog, _ = moving_fixes(te, every=10)
    rng = np.random.default_rng(5)
    n = min(3000, len(tlat))
    pick = rng.choice(len(tlat), n, replace=False) if n else np.zeros(0, int)
    nl, nlo, nc = tlat[pick], tlon[pick], tcog[pick]
    # synthetic: 4 km perpendicular offset, and wrong-way (same place, reversed course)
    off_lat = nl + 4 / 111.195 * np.cos(np.radians(nc + 90))
    off_lon = nlo + 4 / (111.195 * np.cos(np.radians(nl))) * np.sin(np.radians(nc + 90))
    lats = np.r_[nl, off_lat, nl]
    lons = np.r_[nlo, off_lon, nlo]
    cogs = np.r_[nc, nc, (nc + 180) % 360]
    y = np.r_[np.zeros(n), np.ones(n), np.ones(n)]
    dev = lm.deviation_km(lats, lons, cogs)
    ok = ~np.isnan(dev)
    base = nearest_any_km(lat, lon, lats, lons)
    m_model = classification_metrics(y[ok], dev[ok], (lm.percentile(dev[ok]) >= 0.99).astype(int))
    m_base = classification_metrics(y[ok], base[ok], (base[ok] >= np.quantile(base[ok][y[ok] == 0], 0.99)).astype(int))
    per = {}
    for k, sl in (("offset_4km", slice(n, 2 * n)), ("wrong_way", slice(2 * n, 3 * n))):
        okn, oks = ok[:n], ok[sl]
        per[k] = {
            "model": round(float(roc_auc_score(np.r_[np.zeros(okn.sum()), np.ones(oks.sum())],
                                               np.r_[dev[:n][okn], dev[sl][oks]])), 4),
            "density_baseline": round(float(roc_auc_score(np.r_[np.zeros(okn.sum()), np.ones(oks.sum())],
                                                          np.r_[base[:n][okn], base[sl][oks]])), 4),
        }
    gate = registry.Gate("auroc (off-lane + wrong-way synthetic vs normal test fixes)",
                         "model > nearest-training-fix density baseline", m_model["auroc"], m_base["auroc"],
                         m_model["auroc"] > m_base["auroc"])
    v = registry.new_version()
    d = registry.model_dir(name, v)
    d.mkdir(parents=True, exist_ok=True)
    lm.save(d)
    (d / "lanes.geojson").write_text(json.dumps(lm.geojson()), encoding="utf-8")
    registry.save_card(registry.ModelCard(
        name=name, version=v, task="traffic lane learning and deviation-from-lane scoring",
        algorithm="HDBSCAN(min_cluster_size=40) on (x_km, y_km, 3 km x cos/sin COG) of moving fixes",
        created_at=datetime.now(UTC).isoformat(), features=["lat", "lon", "cog"],
        data={**info, "train_points": int(len(lat)), "lanes": len(lm.lanes),
              "coverage_center": [round(lm.lat0, 3), round(lm.lon0, 3)]},
        metrics={"model": m_model, "per_scenario_auroc": per, "covered_fraction": round(float(ok.mean()), 4)},
        baseline={"name": "distance to nearest training fix (any direction)", "metrics": m_base}, gate=gate,
        thresholds={"deviation_percentile_alert": 0.99},
        intended_use="Lane deviation signal for risk fusion and the map's lane overlay (/fleet/lanes).",
        limitations=["Regional: no score outside 30 km of learned lanes.",
                     "Synthetic offsets/wrong-way are proxies for real deviations."]))
    results[name] = (v, gate.passed, m_model, m_base)
    log(f"lanes {name}: AUROC {m_model['auroc']} vs density {m_base['auroc']} -> {'PASS' if gate.passed else 'FAIL'}")


def _train_lane_family(a: argparse.Namespace, all_grids: dict[str, list[Grid]], data_info: dict[str, Any],
                       results: dict[str, Any]) -> None:
    train_and_card_lanes("lanes_dma", all_grids["train"], all_grids["calib"], all_grids["test"], data_info, results)

    if a.live_lanes:
        now = datetime.now(UTC)
        live = load_db(a.dsn, now - timedelta(hours=a.live_hours), now)
        if len(live):
            t_min, t_max = live["t"].min().to_pydatetime(), live["t"].max().to_pydatetime()
            span = t_max - t_min
            b1, b2 = t_min + span * 0.6, t_min + span * 0.8
            lg = {k: list(grids(live[(live["t"] >= lo) & (live["t"] < hi)])) for k, (lo, hi) in
                  (("train", (t_min, b1)), ("calib", (b1, b2)), ("test", (b2, t_max + timedelta(seconds=1))))}
            info = {"source": "live AISStream (vessel_positions)", "split": {
                "train": [t_min.isoformat(), b1.isoformat()], "calib": [b1.isoformat(), b2.isoformat()],
                "test": [b2.isoformat(), t_max.isoformat()]}, "hours": round(span.total_seconds() / 3600, 1)}
            train_and_card_lanes("lanes_live", lg["train"], lg["calib"], lg["test"], info, results)
    if a.only == "lanes" and not a.no_promote:
        for name, (ver, passed, *_r) in results.items():
            if passed:
                registry.promote(name, ver)
            log(f"{name} {ver}: gate {'PASS' if passed else 'FAIL'}{', promoted' if passed and not a.no_promote else ''}")


def _train_behaviour(a: argparse.Namespace, all_grids: dict[str, list[Grid]], split: Split, data_info: dict[str, Any],
                     results: dict[str, Any], coast_: Any, ports: Any) -> None:
    """Anomaly, lanes, similarity and risk models."""
    ws = {k: build_windows(v, split, coast_, ports) for k, v in all_grids.items()}
    for k, w in ws.items():
        log(f"{k}: {len(w.X):,} windows")
    data_info["windows"] = {k: int(len(w.X)) for k, w in ws.items()}
    data_info["vessels"] = {k: int(w.meta["mmsi"].nunique()) for k, w in ws.items()}

    # ---------------- anomaly (Isolation Forest) -------------------------------------------
    log("training Isolation Forest")
    am = train_anomaly(ws["train"].X, ws["calib"].X, FEATURES)
    test_grids = {(g.mmsi, g.source): g for g in all_grids["test"]}
    sX, sS, smeta, sgrids = synthetic_windows(test_grids, ws["test"], coast_, ports, a.per_scenario)
    X_eval = np.r_[ws["test"].X, sX]
    y = np.r_[np.zeros(len(ws["test"].X)), np.ones(len(sX))]
    score = am.score(X_eval)
    ml = classification_metrics(y, score, (score >= am.threshold).astype(int))
    tmeta = ws["test"].meta
    eval_windows = [(test_grids[(int(r.mmsi), str(r.source))], int(r.grid_start)) for r in tmeta.itertuples()] + \
        [(g, int(m["grid_start"])) for g, (_, m) in zip(sgrids, smeta.iterrows(), strict=True)]
    log(f"running Phase 6 rules on {len(eval_windows):,} test windows")
    rflags = rule_flags(eval_windows, training_baselines(ws["train"]))
    rules = classification_metrics(y, rflags, rflags.astype(int))
    per_scn = {}
    n0 = len(ws["test"].X)
    for name in SCENARIOS:
        m = np.flatnonzero(smeta["scenario"].to_numpy() == name) + n0
        per_scn[name] = {"n": int(len(m)), "ml_recall": round(float((score[m] >= am.threshold).mean()), 4),
                         "rules_recall": round(float(rflags[m].mean()), 4)}
    gate = registry.Gate("auprc (synthetic scenarios vs normal test windows)", "model > Phase 6 rules",
                         ml["auprc"], rules["auprc"], ml["auprc"] > rules["auprc"])
    v = registry.new_version()
    d = registry.model_dir("anomaly_iforest", v)
    d.mkdir(parents=True, exist_ok=True)
    am.save(d)
    card = registry.ModelCard(
        name="anomaly_iforest", version=v, task="behavioural anomaly detection on 30-min windows",
        algorithm=IF_ALGO, created_at=datetime.now(UTC).isoformat(), features=FEATURES, data=data_info,
        metrics={"model": ml, "per_scenario": per_scn, "test_normal_windows": n0, "synthetic_windows": len(sX),
                 "synthetic_note": "labels are injected scenarios (synthetic=true); 'normal' test windows may "
                                   "contain unlabelled real anomalies, so precision is a lower bound"},
        baseline={"name": "Phase 6 rule detectors on the same windows (jump, speed cap/baseline, sudden speed "
                          "change, reversal, zig-zag)", "metrics": rules},
        gate=gate, thresholds={"alert_score": round(am.threshold, 5), "target_alert_rate": am.alert_rate},
        intended_use="Second-opinion behavioural anomaly signal for the risk fusion and analyst triage; "
                     "every alert lists the features that drove it (occlusion attribution).",
        limitations=["Trained on Danish waters for one day; applied elsewhere relying on location-independent "
                     "features (distance to coast/port are generic).",
                     "Loitering and AIS gaps need > 30 min context: rules handle them, this model mostly "
                     "cannot.", "Synthetic scenarios are simplified; real deceptive behaviour is subtler."],
        params={"n_estimators": 300, "window_min": 30, "stride_min": 10})
    registry.save_card(card)
    results["anomaly_iforest"] = (v, gate.passed, ml, rules)
    log(f"anomaly: AUPRC {ml['auprc']} vs rules {rules['auprc']} -> gate {'PASS' if gate.passed else 'FAIL'}")

    # ---------------- lanes ------------------------------------------------------------------
    _train_lane_family(a, all_grids, data_info, results)

    # ---------------- similarity ---------------------------------------------------------------
    log("building similarity index")
    ref = WindowSet(np.r_[ws["train"].X, ws["calib"].X], np.r_[ws["train"].shapes, ws["calib"].shapes],
                    pd.concat([ws["train"].meta, ws["calib"].meta], ignore_index=True))
    sim = build_index(ref.X, ref.shapes, ref.meta, ws["train"].X)
    calibrate_rarity(sim, ws["calib"].X, ws["calib"].shapes, ws["calib"].meta)
    # (a) retrieval: is the same vessel's next window among its 10 nearest test windows?
    test_sim = build_index(ws["test"].X, ws["test"].shapes, ws["test"].meta, ws["train"].X, scaler=sim.scaler)
    hits, total, rand = 0, 0, []
    for cohort, tmeta_c in test_sim.meta.items():
        key = {(int(r.mmsi), pd.Timestamp(r.start)): i for i, r in enumerate(tmeta_c.itertuples())}
        for i, r in enumerate(tmeta_c.itertuples()):
            nxt = key.get((int(r.mmsi), pd.Timestamp(r.start) + timedelta(minutes=10)))
            if nxt is None:
                continue
            labels, _ = test_sim.cohorts[cohort].knn_query(test_sim.vectors[cohort][i][None, :], k=11)
            hits += int(nxt in set(labels[0][1:]))
            total += 1
            rand.append(10 / max(1, len(tmeta_c) - 1))
    recall10 = hits / total if total else 0.0
    random10 = float(np.mean(rand)) if rand else 0.0
    # (b) synthetic rarity
    rare_norm = mean_knn_distance(sim, ws["test"].X, ws["test"].shapes, ws["test"].meta)
    rare_syn = mean_knn_distance(sim, sX, sS, smeta)
    okn, oks = ~np.isnan(rare_norm), ~np.isnan(rare_syn)
    syn_auroc = float(roc_auc_score(np.r_[np.zeros(okn.sum()), np.ones(oks.sum())],
                                    np.r_[rare_norm[okn], rare_syn[oks]])) if okn.any() and oks.any() else 0.0
    gate = registry.Gate("next-window recall@10 and synthetic-rarity AUROC",
                         "recall@10 >= 5x random retrieval AND rarity AUROC >= 0.6",
                         round(recall10, 4), round(5 * random10, 4), recall10 >= 5 * random10 and syn_auroc >= 0.6)
    v = registry.new_version()
    d = registry.model_dir("similarity_hnsw", v)
    d.mkdir(parents=True, exist_ok=True)
    sim.save(d)
    registry.save_card(registry.ModelCard(
        name="similarity_hnsw", version=v, task="behavioural similarity search and rarity",
        algorithm="hnswlib HNSW (M=16, ef=64) over standardised behaviour features + heading-aligned shape "
                  "and speed profile, per vessel-class cohort",
        created_at=datetime.now(UTC).isoformat(), features=[*FEATURES[:12], "shape_x[8]", "shape_y[8]", "speed[8]"],
        data={**data_info, "reference_windows": int(len(ref.X)),
              "cohorts": {c: int(len(m)) for c, m in sim.meta.items()}},
        metrics={"next_window_recall_at_10": round(recall10, 4), "queries": total,
                 "synthetic_rarity_auroc": round(syn_auroc, 4)},
        baseline={"name": "random retrieval within cohort", "recall_at_10": round(random10, 4)}, gate=gate,
        intended_use="'Similar behaviour' lookups (/vessels/{mmsi}/similar) and the rarity signal in risk fusion.",
        limitations=["Reference corpus is Danish waters (2 days); live windows are compared against it.",
                     "Similarity is behavioural, not identity: it never claims two windows are the same ship."]))
    results["similarity_hnsw"] = (v, gate.passed, {"recall10": recall10, "rarity_auroc": syn_auroc}, random10)
    log(f"similarity: recall@10 {recall10:.3f} vs random {random10:.4f}, rarity AUROC {syn_auroc:.3f}")

    # ---------------- risk fusion thresholds ------------------------------------------------------
    cal_scores = am.percentile(am.score(ws["calib"].X))
    cal_rare = mean_knn_distance(sim, ws["calib"].X[:5000], ws["calib"].shapes[:5000], ws["calib"].meta.iloc[:5000])
    risks = []
    for i in range(min(5000, len(cal_scores))):
        cohort = str(ws["calib"].meta.iloc[i]["vessel_class"])
        rp = sim.rarity_percentile(cohort, float(cal_rare[i])) if not np.isnan(cal_rare[i]) else None
        risks.append(fuse([Signal("rules", 0.0), Signal("ml_anomaly", ramp(float(cal_scores[i]))),
                           Signal("behavioural_rarity", ramp(rp))], {"warning": 1, "critical": 1})["risk_score"])
    thresholds = calibrate_thresholds(np.asarray(risks))
    v = registry.new_version()
    registry.model_dir("risk_fusion", v).mkdir(parents=True, exist_ok=True)
    (registry.model_dir("risk_fusion", v) / "thresholds.json").write_text(json.dumps(thresholds), encoding="utf-8")
    registry.save_card(registry.ModelCard(
        name="risk_fusion", version=v, task="fused vessel risk score 0-1 with NOMINAL/WARNING/CRITICAL",
        algorithm="weighted noisy-OR over rule, Isolation-Forest, lane-deviation and rarity signals",
        created_at=datetime.now(UTC).isoformat(), features=["rules", "ml_anomaly", "lane_deviation",
                                                              "behavioural_rarity"],
        data={**data_info, "calibration_windows": len(risks)},
        metrics={"calib_risk_quantiles": {q: round(float(np.quantile(risks, q)), 4) for q in (0.5, 0.9, 0.95, 0.99)}},
        baseline={"name": "fixed thresholds 0.4 / 0.75"},
        gate=registry.Gate("thresholds", "calibration artifact (no learned parameters)", None, None, True),
        thresholds=thresholds,
        intended_use="Single triage score per vessel; contributions are always listed.",
        limitations=["Rule signal was 0 on DMA calibration windows (rules not run there), so thresholds "
                     "reflect model signals only.", "Weights are expert-set, not learned."]))
    results["risk_fusion"] = (v, True, thresholds, None)


def _train_trajectory(a: argparse.Namespace, all_grids: dict[str, list[Grid]], split: Split, data_info: dict[str, Any],
                      results: dict[str, Any]) -> None:
    """Kalman, LSTM and Transformer predictors."""
    # ---------------- trajectory prediction -----------------------------------------------------
    log("building prediction samples")
    pred = build_pred(all_grids["train"] + all_grids["calib"] + all_grids["test"], split, stride=a.stride)
    sel = {k: pred.split == k for k in ("train", "calib", "test")}
    log(f"prediction samples: { {k: int(v.sum()) for k, v in sel.items()} }")
    Xte, Lte, Yte = pred.X[sel["test"]], pred.last[sel["test"]], pred.Y[sel["test"]]
    Xca, Lca, Yca = pred.X[sel["calib"]], pred.last[sel["calib"]], pred.Y[sel["calib"]]
    dr = metrics(errors_nm(dead_reckoning(Lte), Yte))
    sub = np.random.default_rng(3).choice(len(Xca), min(20000, len(Xca)), replace=False)
    q, r, kal_cal = tune_kalman(Xca[sub], Yca[sub])
    kal = metrics(errors_nm(kalman_cv(Xte, q, r), Yte))
    best_name, best = min((("dead_reckoning", dr), ("kalman", kal)), key=lambda t: t[1]["fde_30min_nm"])
    pred_info = {**data_info, "samples": {k: int(v.sum()) for k, v in sel.items()},
                 "horizons_min": list(HORIZONS_MIN), "min_sog_knots": 2.0, "stride_min": a.stride}

    def gate_vs(model_m: dict[str, float], base_m: dict[str, float], base_name: str) -> registry.Gate:
        ok = all(model_m[f"fde_{h}min_nm"] <= 0.95 * base_m[f"fde_{h}min_nm"] for h in (30, 60))
        return registry.Gate("FDE@30 and FDE@60 (nm, test split)", f">= 5% better than {base_name}",
                             model_m["fde_30min_nm"], base_m["fde_30min_nm"], ok)

    v = registry.new_version()
    d = registry.model_dir("trajectory_kalman", v)
    d.mkdir(parents=True, exist_ok=True)
    (d / "params.json").write_text(json.dumps({"q": q, "r": r}), encoding="utf-8")
    kal_err = errors_nm(kalman_cv(Xca, q, r), Yca)
    kal_q = {str(h): [round(float(np.quantile(kal_err[:, i], p)), 4) for p in (0.5, 0.9)]
             for i, h in enumerate(HORIZONS_MIN)}
    (d / "calib_err_quantiles.json").write_text(json.dumps(kal_q), encoding="utf-8")
    g = gate_vs(kal, dr, "dead reckoning")
    registry.save_card(registry.ModelCard(
        name="trajectory_kalman", version=v, task="trajectory prediction 5-60 min",
        algorithm="constant-velocity Kalman filter, q/r grid-searched on calibration split",
        created_at=datetime.now(UTC).isoformat(), features=["x_km", "y_km"], data=pred_info,
        metrics={"model": kal, "calib": kal_cal}, baseline={"name": "dead reckoning", "metrics": dr}, gate=g,
        thresholds={"calib_err_quantiles_nm": kal_q}, params={"q": q, "r": r},
        intended_use="Baseline predictor with calibrated uncertainty.",
        limitations=["Straight-line motion model: cannot anticipate turns at waypoints."]))
    results["trajectory_kalman"] = (v, g.passed, kal, dr)
    log(f"prediction baselines: DR FDE@30 {dr['fde_30min_nm']} nm, Kalman {kal['fde_30min_nm']} nm")

    for kind in ("lstm", "transformer"):
        log(f"training {kind}")
        model, info = train_learned(kind, pred.X[sel["train"]], pred.last[sel["train"]], pred.Y[sel["train"]],
                                    Xca, Lca, Yca, epochs=a.epochs, log=log)
        mm = metrics(errors_nm(model.predict(Xte, Lte), Yte))
        per_class = {}
        for cls in ("cargo", "tanker", "passenger", "fishing"):
            m = pred.vessel_class[sel["test"]] == cls
            if m.sum() >= 100:
                per_class[cls] = {"n": int(m.sum()),
                                  "model_fde_30": metrics(errors_nm(model.predict(Xte[m], Lte[m]), Yte[m]))["fde_30min_nm"],
                                  "dr_fde_30": metrics(errors_nm(dead_reckoning(Lte[m]), Yte[m]))["fde_30min_nm"]}
        g = gate_vs(mm, best, best_name)
        v = registry.new_version()
        d = registry.model_dir(f"trajectory_{kind}", v)
        d.mkdir(parents=True, exist_ok=True)
        model.save(d)
        registry.save_card(registry.ModelCard(
            name=f"trajectory_{kind}", version=v, task="trajectory prediction 5-60 min",
            algorithm=("2-layer LSTM (64)" if kind == "lstm" else "2-layer Transformer encoder (d=64, 4 heads)")
            + " predicting a residual on dead reckoning; smooth-L1 loss, AdamW with cosine decay; "
            "early stopping on calibration ADE",
            created_at=datetime.now(UTC).isoformat(),
            features=["x_km", "y_km", "sog/20", "sin_cog", "cos_cog", "observed"], data=pred_info,
            metrics={"model": mm, "per_class": per_class, "training": info},
            baseline={"name": best_name, "metrics": best, "dead_reckoning": dr, "kalman": kal}, gate=g,
            thresholds={"calib_err_quantiles_nm": model.calib_err_quantiles},
            intended_use="Short-horizon track prediction with calibrated uncertainty radii.",
            limitations=[f"Trained on Danish waters ({len(days_of(a.train))} day(s)); live-rate thinning simulated.",
                         "Inputs need >= 90% observed minutes in the last 30 min; otherwise the API falls "
                         "back to dead reckoning."]))
        results[f"trajectory_{kind}"] = (v, g.passed, mm, best)
        log(f"{kind}: FDE@30 {mm['fde_30min_nm']} vs {best_name} {best['fde_30min_nm']} -> {'PASS' if g.passed else 'FAIL'}")


# -- main -------------------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--train", required=True, help="day, or inclusive range first:last")
    ap.add_argument("--calib", required=True, help="day, or inclusive range first:last")
    ap.add_argument("--test", required=True, help="day, or inclusive range first:last")
    ap.add_argument("--dsn", default=DSN_DEFAULT)
    ap.add_argument("--per-scenario", type=int, default=400)
    ap.add_argument("--epochs", type=int, default=30)
    ap.add_argument("--stride", type=int, default=5, help="minutes between trajectory samples")
    ap.add_argument("--live-lanes", action="store_true")
    ap.add_argument("--live-hours", type=float, default=24, help="hours of live history for lanes_live")
    ap.add_argument("--no-promote", action="store_true")
    ap.add_argument("--only", choices=["lanes", "trajectory"], help="retrain a single model family")
    a = ap.parse_args()

    split = Split(day_range(a.train), day_range(a.calib), day_range(a.test))
    data_info = {"source": "Danish Maritime Authority open AIS (aisdata.ais.dk), Class A",
                 "days": {"train": a.train, "calib": a.calib, "test": a.test}, "split": split.as_dict(),
                 "preprocessing": f"30 s DMA thinning, then live-rate thinning (log-normal intervals, median "
                                  f"{LIVE_MEDIAN_S:.0f} s) to match AISStream; 1-min grid; no interpolation "
                                  f"across > 10 min gaps"}
    t0 = time.time()
    coast_ = coast()
    ports = Ports.from_db(a.dsn)
    # One day at a time: a day is ~3 M raw fixes, 90 days would not fit in memory at once. Grids are built
    # per day anyway (thinned to the live reporting rate), so the result is the same as loading all first.
    log("loading DMA days")
    all_grids: dict[str, list[Grid]] = {"train": [], "calib": [], "test": []}
    n_fixes, vessels = 0, set()
    for spec, name in ((a.train, "train"), (a.calib, "calib"), (a.test, "test")):
        for day in days_of(spec):
            part = load_dma([day])
            part["vessel_class"] = part["vessel_class"].replace({"sar": "other", "military": "other"})
            n_fixes += len(part)
            vessels.update(part["mmsi"].unique().tolist())
            all_grids[name] += list(grids(part, thin_median_s=LIVE_MEDIAN_S, seed=int(day.replace('-', '')) % 100_000))
            del part
        log(f"{name}: {len(all_grids[name])} vessel grids")
    log(f"{n_fixes:,} fixes, {len(vessels):,} vessels")

    if a.only == "lanes":
        lane_results: dict[str, Any] = {}
        _train_lane_family(a, all_grids, data_info, lane_results)
        return

    results: dict[str, Any] = {}
    if a.only != "trajectory":
        _train_behaviour(a, all_grids, split, data_info, results, coast_, ports)
    _train_trajectory(a, all_grids, split, data_info, results)

    # ---------------- promotion -------------------------------------------------------------------
    summary = {}
    for name, (ver, passed, *_rest) in results.items():
        promoted = False
        if passed and not a.no_promote:
            registry.promote(name, ver)
            promoted = True
        summary[name] = {"version": ver, "gate_passed": passed, "promoted": promoted}
    log(f"done in {(time.time() - t0) / 60:.1f} min")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
