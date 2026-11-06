# Model card: trajectory_lstm 20261106-171010

* **Task:** trajectory prediction 5-60 min
* **Algorithm:** 2-layer LSTM (64) predicting a residual on dead reckoning; smooth-L1 loss, AdamW with cosine decay; early stopping on calibration ADE
* **Created:** 2026-11-06T17:10:10.845661+00:00
* **Promoted:** True

## Gate

`FDE@30 and FDE@60 (nm, test split)`: model 0.8347 vs baseline 0.933. Rule: >= 5% better than kalman. **PASSED**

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
    "fde_5min_nm": 0.062,
    "fde_15min_nm": 0.3036,
    "fde_30min_nm": 0.8347,
    "fde_60min_nm": 2.1975,
    "ade_nm": 0.8495,
    "p90_5min_nm": 0.1619,
    "p90_15min_nm": 0.8519,
    "p90_30min_nm": 2.2951,
    "p90_60min_nm": 5.6837
  },
  "per_class": {
    "cargo": {
      "n": 21937,
      "model_fde_30": 0.5979,
      "dr_fde_30": 0.6081
    },
    "tanker": {
      "n": 8768,
      "model_fde_30": 0.6758,
      "dr_fde_30": 0.6834
    },
    "passenger": {
      "n": 6992,
      "model_fde_30": 1.7465,
      "dr_fde_30": 2.3845
    },
    "fishing": {
      "n": 8430,
      "model_fde_30": 0.572,
      "dr_fde_30": 0.6129
    }
  },
  "training": {
    "history": [
      {
        "epoch": 1,
        "train_loss": 0.11189,
        "calib_ade_nm": 0.995
      },
      {
        "epoch": 2,
        "train_loss": 0.10648,
        "calib_ade_nm": 0.9353
      },
      {
        "epoch": 3,
        "train_loss": 0.10048,
        "calib_ade_nm": 0.9323
      },
      {
        "epoch": 4,
        "train_loss": 0.09784,
        "calib_ade_nm": 0.8989
      },
      {
        "epoch": 5,
        "train_loss": 0.09556,
        "calib_ade_nm": 0.8917
      },
      {
        "epoch": 6,
        "train_loss": 0.09484,
        "calib_ade_nm": 0.8906
      },
      {
        "epoch": 7,
        "train_loss": 0.09388,
        "calib_ade_nm": 0.8839
      },
      {
        "epoch": 8,
        "train_loss": 0.09258,
        "calib_ade_nm": 0.8736
      },
      {
        "epoch": 9,
        "train_loss": 0.0916,
        "calib_ade_nm": 0.869
      },
      {
        "epoch": 10,
        "train_loss": 0.09162,
        "calib_ade_nm": 0.865
      },
      {
        "epoch": 11,
        "train_loss": 0.09076,
        "calib_ade_nm": 0.864
      },
      {
        "epoch": 12,
        "train_loss": 0.09026,
        "calib_ade_nm": 0.8599
      },
      {
        "epoch": 13,
        "train_loss": 0.08976,
        "calib_ade_nm": 0.8619
      },
      {
        "epoch": 14,
        "train_loss": 0.08937,
        "calib_ade_nm": 0.8573
      },
      {
        "epoch": 15,
        "train_loss": 0.08847,
        "calib_ade_nm": 0.8565
      },
      {
        "epoch": 16,
        "train_loss": 0.08807,
        "calib_ade_nm": 0.8549
      },
      {
        "epoch": 17,
        "train_loss": 0.08749,
        "calib_ade_nm": 0.8458
      },
      {
        "epoch": 18,
        "train_loss": 0.08695,
        "calib_ade_nm": 0.8484
      },
      {
        "epoch": 19,
        "train_loss": 0.08668,
        "calib_ade_nm": 0.8476
      },
      {
        "epoch": 20,
        "train_loss": 0.08619,
        "calib_ade_nm": 0.8443
      },
      {
        "epoch": 21,
        "train_loss": 0.08579,
        "calib_ade_nm": 0.842
      },
      {
        "epoch": 22,
        "train_loss": 0.08537,
        "calib_ade_nm": 0.8425
      },
      {
        "epoch": 23,
        "train_loss": 0.08495,
        "calib_ade_nm": 0.8427
      },
      {
        "epoch": 24,
        "train_loss": 0.08475,
        "calib_ade_nm": 0.8371
      },
      {
        "epoch": 25,
        "train_loss": 0.08443,
        "calib_ade_nm": 0.8377
      },
      {
        "epoch": 26,
        "train_loss": 0.08414,
        "calib_ade_nm": 0.8423
      },
      {
        "epoch": 27,
        "train_loss": 0.08392,
        "calib_ade_nm": 0.8372
      },
      {
        "epoch": 28,
        "train_loss": 0.08385,
        "calib_ade_nm": 0.8382
      },
      {
        "epoch": 29,
        "train_loss": 0.08377,
        "calib_ade_nm": 0.8371
      }
    ],
    "train_seconds": 327.2,
    "train_samples": 65255,
    "best_calib_ade_nm": 0.8371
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
      0.0211,
      0.1541
    ],
    "15": [
      0.0947,
      0.8386
    ],
    "30": [
      0.2982,
      2.2781
    ],
    "60": [
      1.0006,
      5.7005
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
