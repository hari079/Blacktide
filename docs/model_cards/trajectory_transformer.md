# Model card: trajectory_transformer 20261104-202853

* **Task:** trajectory prediction 5-60 min
* **Algorithm:** 2-layer Transformer encoder (d=64, 4 heads) predicting a residual on dead reckoning; smooth-L1 loss; early stopping on calibration ADE
* **Created:** 2026-11-04T20:28:53.171389+00:00
* **Promoted:** True

## Gate

`FDE@30 and FDE@60 (nm, test split)`: model 0.8782 vs baseline 0.9412. Rule: >= 5% better than kalman. **PASSED**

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
  "samples": {
    "train": 21812,
    "calib": 20321,
    "test": 17598
  },
  "horizons_min": [
    5,
    15,
    30,
    60
  ],
  "min_sog_knots": 2.0
}
```

## Metrics (test split)

```json
{
  "model": {
    "fde_5min_nm": 0.0712,
    "fde_15min_nm": 0.3255,
    "fde_30min_nm": 0.8782,
    "fde_60min_nm": 2.3075,
    "ade_nm": 0.8956,
    "p90_5min_nm": 0.1674,
    "p90_15min_nm": 0.9074,
    "p90_30min_nm": 2.4645,
    "p90_60min_nm": 5.9221
  },
  "per_class": {
    "cargo": {
      "n": 7345,
      "model_fde_30": 0.6022,
      "dr_fde_30": 0.608
    },
    "tanker": {
      "n": 2944,
      "model_fde_30": 0.6913,
      "dr_fde_30": 0.6902
    },
    "passenger": {
      "n": 2360,
      "model_fde_30": 1.9234,
      "dr_fde_30": 2.3891
    },
    "fishing": {
      "n": 2799,
      "model_fde_30": 0.5921,
      "dr_fde_30": 0.616
    }
  },
  "training": {
    "history": [
      {
        "epoch": 1,
        "train_loss": 0.12123,
        "calib_ade_nm": 0.9971
      },
      {
        "epoch": 2,
        "train_loss": 0.10991,
        "calib_ade_nm": 0.9845
      },
      {
        "epoch": 3,
        "train_loss": 0.10582,
        "calib_ade_nm": 0.9527
      },
      {
        "epoch": 4,
        "train_loss": 0.10203,
        "calib_ade_nm": 0.9236
      },
      {
        "epoch": 5,
        "train_loss": 0.0988,
        "calib_ade_nm": 0.9083
      },
      {
        "epoch": 6,
        "train_loss": 0.0969,
        "calib_ade_nm": 0.9009
      },
      {
        "epoch": 7,
        "train_loss": 0.09601,
        "calib_ade_nm": 0.8954
      },
      {
        "epoch": 8,
        "train_loss": 0.09501,
        "calib_ade_nm": 0.8978
      },
      {
        "epoch": 9,
        "train_loss": 0.09419,
        "calib_ade_nm": 0.8956
      },
      {
        "epoch": 10,
        "train_loss": 0.09418,
        "calib_ade_nm": 0.8874
      },
      {
        "epoch": 11,
        "train_loss": 0.09326,
        "calib_ade_nm": 0.8963
      },
      {
        "epoch": 12,
        "train_loss": 0.09302,
        "calib_ade_nm": 0.8834
      }
    ],
    "train_seconds": 175.5,
    "train_samples": 21812,
    "best_calib_ade_nm": 0.8834
  }
}
```

## Baseline

```json
{
  "name": "kalman",
  "metrics": {
    "fde_5min_nm": 0.0517,
    "fde_15min_nm": 0.3154,
    "fde_30min_nm": 0.9412,
    "fde_60min_nm": 2.6702,
    "ade_nm": 0.9946,
    "p90_5min_nm": 0.1416,
    "p90_15min_nm": 0.9359,
    "p90_30min_nm": 2.7223,
    "p90_60min_nm": 7.132
  },
  "dead_reckoning": {
    "fde_5min_nm": 0.061,
    "fde_15min_nm": 0.3344,
    "fde_30min_nm": 0.9779,
    "fde_60min_nm": 2.7515,
    "ade_nm": 1.0312,
    "p90_5min_nm": 0.1666,
    "p90_15min_nm": 0.9998,
    "p90_30min_nm": 2.8149,
    "p90_60min_nm": 7.2816
  },
  "kalman": {
    "fde_5min_nm": 0.0517,
    "fde_15min_nm": 0.3154,
    "fde_30min_nm": 0.9412,
    "fde_60min_nm": 2.6702,
    "ade_nm": 0.9946,
    "p90_5min_nm": 0.1416,
    "p90_15min_nm": 0.9359,
    "p90_30min_nm": 2.7223,
    "p90_60min_nm": 7.132
  }
}
```

## Thresholds (calibration split)

```json
{
  "calib_err_quantiles_nm": {
    "5": [
      0.0288,
      0.1651
    ],
    "15": [
      0.0974,
      0.9017
    ],
    "30": [
      0.2906,
      2.4068
    ],
    "60": [
      1.0491,
      6.0193
    ]
  }
}
```

## Features

`x_km`, `y_km`, `sog/20`, `sin_cog`, `cos_cog`, `observed`

## Intended use

Short-horizon track prediction with calibrated uncertainty radii.

## Limitations

* Trained on Danish waters (1 day); live-rate thinning simulated.
* Inputs need >= 90% observed minutes in the last 30 min; otherwise the API falls back to dead reckoning.
