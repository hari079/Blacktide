# Model card: lanes_dma 20261105-031341

* **Task:** traffic lane learning and deviation-from-lane scoring
* **Algorithm:** HDBSCAN(min_cluster_size=40) on (x_km, y_km, 3 km x cos/sin COG) of moving fixes
* **Created:** 2026-11-05T03:13:41.965071+00:00
* **Promoted:** True

## Gate

`auroc (off-lane + wrong-way synthetic vs normal test fixes)`: model 0.7507 vs baseline 0.6471. Rule: model > nearest-training-fix density baseline. **PASSED**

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
  "train_points": 328055,
  "lanes": 123,
  "coverage_center": [
    55.873,
    11.081
  ]
}
```

## Metrics (test split)

```json
{
  "model": {
    "auroc": 0.7507,
    "auprc": 0.8105,
    "precision": 0.6719,
    "recall": 0.0072,
    "f1": 0.0142,
    "false_positive_rate": 0.007
  },
  "per_scenario_auroc": {
    "offset_4km": {
      "model": 0.8053,
      "density_baseline": 0.7942
    },
    "wrong_way": {
      "model": 0.6962,
      "density_baseline": 0.5
    }
  },
  "covered_fraction": 0.9997
}
```

## Baseline

```json
{
  "name": "distance to nearest training fix (any direction)",
  "metrics": {
    "auroc": 0.6471,
    "auprc": 0.777,
    "precision": 0.7087,
    "recall": 0.0122,
    "f1": 0.0239,
    "false_positive_rate": 0.01
  }
}
```

## Thresholds (calibration split)

```json
{
  "deviation_percentile_alert": 0.99
}
```

## Features

`lat`, `lon`, `cog`

## Intended use

Lane deviation signal for risk fusion and the map's lane overlay (/fleet/lanes).

## Limitations

* Regional: no score outside 30 km of learned lanes.
* Synthetic offsets/wrong-way are proxies for real deviations.
