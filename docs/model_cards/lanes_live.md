# Model card: lanes_live 20261105-031343

* **Task:** traffic lane learning and deviation-from-lane scoring
* **Algorithm:** HDBSCAN(min_cluster_size=40) on (x_km, y_km, 3 km x cos/sin COG) of moving fixes
* **Created:** 2026-11-05T03:13:43.731255+00:00
* **Promoted:** True

## Gate

`auroc (off-lane + wrong-way synthetic vs normal test fixes)`: model 0.668 vs baseline 0.6393. Rule: model > nearest-training-fix density baseline. **PASSED**

## Data

```json
{
  "source": "live AISStream (vessel_positions)",
  "split": {
    "train": [
      "2026-11-04T18:16:35.021838+00:00",
      "2026-11-04T23:38:50.676464+00:00"
    ],
    "calib": [
      "2026-11-04T23:38:50.676464+00:00",
      "2026-11-05T01:26:15.894673+00:00"
    ],
    "test": [
      "2026-11-05T01:26:15.894673+00:00",
      "2026-11-05T03:13:41.112882+00:00"
    ]
  },
  "hours": 9.0,
  "train_points": 6881,
  "lanes": 34,
  "coverage_center": [
    50.375,
    0.141
  ]
}
```

## Metrics (test split)

```json
{
  "model": {
    "auroc": 0.668,
    "auprc": 0.7468,
    "precision": 0.0,
    "recall": 0.0,
    "f1": 0.0,
    "false_positive_rate": 0.0
  },
  "per_scenario_auroc": {
    "offset_4km": {
      "model": 0.7275,
      "density_baseline": 0.7787
    },
    "wrong_way": {
      "model": 0.6085,
      "density_baseline": 0.5
    }
  },
  "covered_fraction": 0.9487
}
```

## Baseline

```json
{
  "name": "distance to nearest training fix (any direction)",
  "metrics": {
    "auroc": 0.6393,
    "auprc": 0.7406,
    "precision": 0.6667,
    "recall": 0.027,
    "f1": 0.0519,
    "false_positive_rate": 0.027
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
