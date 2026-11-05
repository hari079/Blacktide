# Model card: risk_fusion 20261104-202439

* **Task:** fused vessel risk score 0-1 with NOMINAL/WARNING/CRITICAL
* **Algorithm:** weighted noisy-OR over rule, Isolation-Forest, lane-deviation and rarity signals
* **Created:** 2026-11-04T20:24:39.848481+00:00
* **Promoted:** True

## Gate

`thresholds`: model None vs baseline None. Rule: calibration artifact (no learned parameters). **PASSED**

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
  },
  "calibration_windows": 5000
}
```

## Metrics (test split)

```json
{
  "calib_risk_quantiles": {
    "0.5": 0.0,
    "0.9": 0.0,
    "0.95": 0.1881,
    "0.99": 0.4357
  }
}
```

## Baseline

```json
{
  "name": "fixed thresholds 0.4 / 0.75"
}
```

## Thresholds (calibration split)

```json
{
  "warning": 0.4,
  "critical": 0.75
}
```

## Features

`rules`, `ml_anomaly`, `lane_deviation`, `behavioural_rarity`

## Intended use

Single triage score per vessel; contributions are always listed.

## Limitations

* Rule signal was 0 on DMA calibration windows (rules not run there), so thresholds reflect model signals only.
* Weights are expert-set, not learned.
