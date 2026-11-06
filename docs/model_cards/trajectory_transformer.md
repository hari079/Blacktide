# Model card: trajectory_transformer 20261106-173915

* **Task:** trajectory prediction 5-60 min
* **Algorithm:** 2-layer Transformer encoder (d=64, 4 heads) predicting a residual on dead reckoning; smooth-L1 loss, AdamW with cosine decay; early stopping on calibration ADE
* **Created:** 2026-11-06T17:39:15.052683+00:00
* **Promoted:** True

## Gate

`FDE@30 and FDE@60 (nm, test split)`: model 0.799 vs baseline 0.933. Rule: >= 5% better than kalman. **PASSED**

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
  "samples": {
    "train": 65255,
    "calib": 60628,
    "test": 52555
  },
  "horizons_min": [
    5,
    15,
    30,
    60
  ],
  "min_sog_knots": 2.0,
  "stride_min": 5
}
```

## Metrics (test split)

```json
{
  "model": {
    "fde_5min_nm": 0.0578,
    "fde_15min_nm": 0.2899,
    "fde_30min_nm": 0.799,
    "fde_60min_nm": 2.122,
    "ade_nm": 0.8172,
    "p90_5min_nm": 0.1564,
    "p90_15min_nm": 0.8223,
    "p90_30min_nm": 2.2251,
    "p90_60min_nm": 5.5734
  },
  "per_class": {
    "cargo": {
      "n": 21937,
      "model_fde_30": 0.5869,
      "dr_fde_30": 0.6081
    },
    "tanker": {
      "n": 8768,
      "model_fde_30": 0.6696,
      "dr_fde_30": 0.6834
    },
    "passenger": {
      "n": 6992,
      "model_fde_30": 1.5935,
      "dr_fde_30": 2.3845
    },
    "fishing": {
      "n": 8430,
      "model_fde_30": 0.5542,
      "dr_fde_30": 0.6129
    }
  },
  "training": {
    "history": [
      {
        "epoch": 1,
        "train_loss": 0.11191,
        "calib_ade_nm": 0.9534
      },
      {
        "epoch": 2,
        "train_loss": 0.09874,
        "calib_ade_nm": 0.8892
      },
      {
        "epoch": 3,
        "train_loss": 0.09488,
        "calib_ade_nm": 0.8872
      },
      {
        "epoch": 4,
        "train_loss": 0.09334,
        "calib_ade_nm": 0.8694
      },
      {
        "epoch": 5,
        "train_loss": 0.09244,
        "calib_ade_nm": 0.8621
      },
      {
        "epoch": 6,
        "train_loss": 0.0911,
        "calib_ade_nm": 0.8629
      },
      {
        "epoch": 7,
        "train_loss": 0.08992,
        "calib_ade_nm": 0.8523
      },
      {
        "epoch": 8,
        "train_loss": 0.08938,
        "calib_ade_nm": 0.8569
      },
      {
        "epoch": 9,
        "train_loss": 0.0886,
        "calib_ade_nm": 0.8487
      },
      {
        "epoch": 10,
        "train_loss": 0.08796,
        "calib_ade_nm": 0.8487
      },
      {
        "epoch": 11,
        "train_loss": 0.08784,
        "calib_ade_nm": 0.8367
      },
      {
        "epoch": 12,
        "train_loss": 0.08679,
        "calib_ade_nm": 0.8359
      },
      {
        "epoch": 13,
        "train_loss": 0.08639,
        "calib_ade_nm": 0.8346
      },
      {
        "epoch": 14,
        "train_loss": 0.08598,
        "calib_ade_nm": 0.8375
      },
      {
        "epoch": 15,
        "train_loss": 0.08548,
        "calib_ade_nm": 0.8294
      },
      {
        "epoch": 16,
        "train_loss": 0.08525,
        "calib_ade_nm": 0.8283
      },
      {
        "epoch": 17,
        "train_loss": 0.08493,
        "calib_ade_nm": 0.8277
      },
      {
        "epoch": 18,
        "train_loss": 0.08434,
        "calib_ade_nm": 0.8284
      },
      {
        "epoch": 19,
        "train_loss": 0.08409,
        "calib_ade_nm": 0.8253
      },
      {
        "epoch": 20,
        "train_loss": 0.08349,
        "calib_ade_nm": 0.8241
      },
      {
        "epoch": 21,
        "train_loss": 0.08325,
        "calib_ade_nm": 0.8198
      },
      {
        "epoch": 22,
        "train_loss": 0.08284,
        "calib_ade_nm": 0.8209
      },
      {
        "epoch": 23,
        "train_loss": 0.08251,
        "calib_ade_nm": 0.8174
      },
      {
        "epoch": 24,
        "train_loss": 0.08225,
        "calib_ade_nm": 0.8167
      },
      {
        "epoch": 25,
        "train_loss": 0.082,
        "calib_ade_nm": 0.8149
      },
      {
        "epoch": 26,
        "train_loss": 0.08183,
        "calib_ade_nm": 0.8144
      },
      {
        "epoch": 27,
        "train_loss": 0.08167,
        "calib_ade_nm": 0.8145
      },
      {
        "epoch": 28,
        "train_loss": 0.08141,
        "calib_ade_nm": 0.8144
      },
      {
        "epoch": 29,
        "train_loss": 0.08136,
        "calib_ade_nm": 0.8141
      },
      {
        "epoch": 30,
        "train_loss": 0.08127,
        "calib_ade_nm": 0.8131
      }
    ],
    "train_seconds": 1729.5,
    "train_samples": 65255,
    "best_calib_ade_nm": 0.8131
  }
}
```

## Baseline

```json
{
  "name": "kalman",
  "metrics": {
    "fde_5min_nm": 0.0515,
    "fde_15min_nm": 0.3125,
    "fde_30min_nm": 0.933,
    "fde_60min_nm": 2.6484,
    "ade_nm": 0.9863,
    "p90_5min_nm": 0.1425,
    "p90_15min_nm": 0.9381,
    "p90_30min_nm": 2.706,
    "p90_60min_nm": 7.032
  },
  "dead_reckoning": {
    "fde_5min_nm": 0.0606,
    "fde_15min_nm": 0.3306,
    "fde_30min_nm": 0.9677,
    "fde_60min_nm": 2.728,
    "ade_nm": 1.0217,
    "p90_5min_nm": 0.1683,
    "p90_15min_nm": 0.9944,
    "p90_30min_nm": 2.781,
    "p90_60min_nm": 7.1821
  },
  "kalman": {
    "fde_5min_nm": 0.0515,
    "fde_15min_nm": 0.3125,
    "fde_30min_nm": 0.933,
    "fde_60min_nm": 2.6484,
    "ade_nm": 0.9863,
    "p90_5min_nm": 0.1425,
    "p90_15min_nm": 0.9381,
    "p90_30min_nm": 2.706,
    "p90_60min_nm": 7.032
  }
}
```

## Thresholds (calibration split)

```json
{
  "calib_err_quantiles_nm": {
    "5": [
      0.0159,
      0.1496
    ],
    "15": [
      0.0849,
      0.8114
    ],
    "30": [
      0.2798,
      2.2136
    ],
    "60": [
      0.9481,
      5.6383
    ]
  }
}
```

## Features

`x_km`, `y_km`, `sog/20`, `sin_cog`, `cos_cog`, `observed`

## Intended use

Short-horizon track prediction with calibrated uncertainty radii.

## Limitations

* Trained on Danish waters (1 day(s)); live-rate thinning simulated.
* Inputs need >= 90% observed minutes in the last 30 min; otherwise the API falls back to dead reckoning.
