# Model card: anomaly_iforest 20261104-202341

* **Task:** behavioural anomaly detection on 30-min windows
* **Algorithm:** sklearn.IsolationForest(n_estimators=300) on standardised window features
* **Created:** 2026-11-04T20:23:41.626119+00:00
* **Promoted:** True

## Gate

`auprc (synthetic scenarios vs normal test windows)`: model 0.3709 vs baseline 0.357. Rule: model > Phase 6 rules. **PASSED**

## Data

```json
{
  "source": "Danish Maritime Authority open AIS (aisdata.ais.dk), Class A",
  "days": {
    "train": "2026-10-30",
    "calib": "2026-10-31",
    "test": "2026-11-01"
  },
  "split": {
    "train": [
      "2026-10-30T00:00:00+00:00",
      "2026-10-31T00:00:00+00:00"
    ],
    "calib": [
      "2026-10-31T00:00:00+00:00",
      "2026-11-01T00:00:00+00:00"
    ],
    "test": [
      "2026-11-01T00:00:00+00:00",
      "2026-11-02T00:00:00+00:00"
    ]
  },
  "preprocessing": "30 s DMA thinning, then live-rate thinning (log-normal intervals, median 200 s) to match AISStream; 1-min grid; no interpolation across > 10 min gaps",
  "windows": {
    "train": 154746,
    "calib": 154370,
    "test": 147900
  },
  "vessels": {
    "train": 2143,
    "calib": 2290,
    "test": 2080
  }
}
```

## Metrics (test split)

```json
{
  "model": {
    "auroc": 0.9356,
    "auprc": 0.3709,
    "precision": 0.3703,
    "recall": 0.419,
    "f1": 0.3932,
    "false_positive_rate": 0.0096
  },
  "per_scenario": {
    "loitering": {
      "n": 400,
      "ml_recall": 0.0,
      "rules_recall": 0.0
    },
    "speed_spike": {
      "n": 400,
      "ml_recall": 1.0,
      "rules_recall": 0.805
    },
    "zigzag": {
      "n": 400,
      "ml_recall": 0.9025,
      "rules_recall": 0.0
    },
    "heading_drift": {
      "n": 400,
      "ml_recall": 0.0025,
      "rules_recall": 0.0
    },
    "position_jump": {
      "n": 400,
      "ml_recall": 0.19,
      "rules_recall": 1.0
    }
  },
  "test_normal_windows": 147900,
  "synthetic_windows": 2000,
  "synthetic_note": "labels are injected scenarios (synthetic=true); 'normal' test windows may contain unlabelled real anomalies, so precision is a lower bound"
}
```

## Baseline

```json
{
  "name": "Phase 6 rule detectors on the same windows (jump, speed cap/baseline, sudden speed change, reversal, zig-zag)",
  "metrics": {
    "auroc": 0.6804,
    "auprc": 0.357,
    "precision": 0.9652,
    "recall": 0.361,
    "f1": 0.5255,
    "false_positive_rate": 0.0002
  }
}
```

## Thresholds (calibration split)

```json
{
  "alert_score": 0.54891,
  "target_alert_rate": 0.01
}
```

## Features

`sog_mean`, `sog_std`, `sog_max`, `accel_abs_mean`, `accel_abs_max`, `jerk_abs_mean`, `turn_abs_mean`, `turn_abs_max`, `cog_change_std`, `straightness`, `gyration_km`, `speed_mismatch`, `log_dist_coast_km`, `log_dist_port_km`, `hour_sin`, `hour_cos`, `observed_frac`, `fixes_per_hour`, `class_cargo`, `class_tanker`, `class_passenger`, `class_fishing`, `class_tug`, `class_pleasure`, `class_other`, `class_unknown`

## Intended use

Second-opinion behavioural anomaly signal for the risk fusion and analyst triage; every alert lists the features that drove it (occlusion attribution).

## Limitations

* Trained on Danish waters for one day; applied elsewhere relying on location-independent features (distance to coast/port are generic).
* Loitering and AIS gaps need > 30 min context: rules handle them, this model mostly cannot.
* Synthetic scenarios are simplified; real deceptive behaviour is subtler.
