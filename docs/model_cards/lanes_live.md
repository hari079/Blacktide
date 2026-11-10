# Model card: lanes_live 20261110-081928

* **Task:** traffic lane learning and deviation-from-lane scoring
* **Algorithm:** HDBSCAN(min_cluster_size=40) on (x_km, y_km, 3 km x cos/sin COG) of moving fixes
* **Created:** 2026-11-10T08:19:28.508607+00:00
* **Promoted:** True

## Gate

`auroc (off-lane + wrong-way synthetic vs normal test fixes)`: model 0.6538 vs baseline 0.6478. Rule: model > nearest-training-fix density baseline. **PASSED**

## Data

```json
{
  "source": "live AISStream (vessel_positions)",
  "split": {
    "train": [
      "2026-11-09T13:41:38.166564+00:00",
      "2026-11-10T00:51:34.914641+00:00"
    ],
    "calib": [
      "2026-11-10T00:51:34.914641+00:00",
      "2026-11-10T04:34:53.830666+00:00"
    ],
    "test": [
      "2026-11-10T04:34:53.830666+00:00",
      "2026-11-10T08:18:12.746692+00:00"
    ]
  },
  "hours": 18.6,
  "train_points": 116230,
  "lanes": 151,
  "coverage_center": [
    51.817,
    4.983
  ]
}
```

## Metrics (test split)

```json
{
  "model": {
    "auroc": 0.6538,
    "auprc": 0.7407,
    "precision": 0.7119,
    "recall": 0.0072,
    "f1": 0.0142,
    "false_positive_rate": 0.0058
  },
  "per_scenario_auroc": {
    "offset_4km": {
      "model": 0.7583,
      "density_baseline": 0.7957
    },
    "wrong_way": {
      "model": 0.5493,
      "density_baseline": 0.5
    }
  },
  "covered_fraction": 0.9789
}
```

## Baseline

```json
{
  "name": "distance to nearest training fix (any direction)",
  "metrics": {
    "auroc": 0.6478,
    "auprc": 0.7469,
    "precision": 0.6809,
    "recall": 0.0109,
    "f1": 0.0215,
    "false_positive_rate": 0.0102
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
