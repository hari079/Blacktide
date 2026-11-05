# Model card: similarity_hnsw 20261104-202435

* **Task:** behavioural similarity search and rarity
* **Algorithm:** hnswlib HNSW (M=16, ef=64) over standardised behaviour features + heading-aligned shape and speed profile, per vessel-class cohort
* **Created:** 2026-11-04T20:24:36.459384+00:00
* **Promoted:** True

## Gate

`next-window recall@10 and synthetic-rarity AUROC`: model 0.1221 vs baseline 0.0027. Rule: recall@10 >= 5x random retrieval AND rarity AUROC >= 0.6. **PASSED**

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
  "reference_windows": 309116,
  "cohorts": {
    "cargo": 75839,
    "fishing": 64294,
    "other": 63568,
    "passenger": 43711,
    "pleasure": 7033,
    "tanker": 30507,
    "tug": 17356,
    "unknown": 6808
  }
}
```

## Metrics (test split)

```json
{
  "next_window_recall_at_10": 0.1221,
  "queries": 131272,
  "synthetic_rarity_auroc": 0.9166
}
```

## Baseline

```json
{
  "name": "random retrieval within cohort",
  "recall_at_10": 0.0005
}
```

## Features

`sog_mean`, `sog_std`, `sog_max`, `accel_abs_mean`, `accel_abs_max`, `jerk_abs_mean`, `turn_abs_mean`, `turn_abs_max`, `cog_change_std`, `straightness`, `gyration_km`, `speed_mismatch`, `shape_x[8]`, `shape_y[8]`, `speed[8]`

## Intended use

'Similar behaviour' lookups (/vessels/{mmsi}/similar) and the rarity signal in risk fusion.

## Limitations

* Reference corpus is Danish waters (2 days); live windows are compared against it.
* Similarity is behavioural, not identity: it never claims two windows are the same ship.
