# ML layer (Phase 7)

Package: `models/`. Training: `python -m models.train --train <day> --calib <day> --test <day> [--live-lanes]`.
Every trained model gets a versioned directory `artifacts/models/<name>/<version>/` with a model card
(`card.md`, `card.json`): data, chronological split, test metrics, the baseline it was compared against, the
promotion gate, thresholds, intended use and limitations. **Only promoted versions are served**, and a version
is promoted only if it beat its baseline on the held-out test split. Promoted cards are copied to
`docs/model_cards/`.

## Data

* Danish Maritime Authority open AIS (`scripts/fetch_dma.py`): 3 days, Class A, reduced to Parquet
  (2026-10-30 train, 2026-10-31 calibration, 2026-11-01 test).
* **Strict chronological split by day.** A window belongs to the split of its end and is dropped if it
  straddles a boundary. Prediction samples are dropped if any target time crosses into the next split.
* **Matched to deployment.** AISStream delivers a fix every ~3–4 min per ship, DMA every few seconds. DMA tracks
  are thinned to log-normal intervals (median 200 s) before anything is computed, then resampled to a 1-min grid
  that never interpolates across more than 10 min of silence.
* **Synthetic scenarios (validation only).** Loitering, speed spike, zig-zag, heading drift and position jump are
  injected into copies of real test windows and tagged `synthetic=true`. They are never written to the database.

## Models

| Model | What | Baseline it must beat | Serving |
|:---|:---|:---|:---|
| `anomaly_iforest` | Isolation Forest on 26 engineered 30-min window features (speed/accel/jerk/turn stats, straightness, gyration, speed mismatch, distance to coast and port, solar hour, class) | Phase 6 rule detectors on the same windows (AUPRC on synthetic vs normal) | `ml_anomaly` findings with occlusion attributions; risk signal |
| `lanes_dma`, `lanes_live` | HDBSCAN on (x, y, heading) of moving fixes. Deviation = distance to nearest direction-compatible lane point | density of training fixes, any direction (AUROC on off-lane + wrong-way) | risk signal; `/fleet/lanes` |
| `similarity_hnsw` | HNSW index of behaviour + shape embeddings per class cohort | random retrieval (next-window recall@10) + rarity AUROC ≥ 0.6 | `/vessels/{mmsi}/similar`; rarity risk signal |
| `trajectory_kalman` | constant-velocity Kalman filter (q, r tuned on calibration) | dead reckoning (FDE@30/60 ≥ 5 % better) | `/predict?method=kalman` |
| `trajectory_lstm`, `trajectory_transformer` | residual on dead reckoning from the 30-min input sequence | best of dead reckoning / Kalman (FDE@30/60 ≥ 5 % better) | `/predict?method=lstm|transformer` |
| `risk_fusion` | weighted noisy-OR of rules, Isolation Forest, lane deviation, rarity; thresholds from calibration | — (calibration artifact) | `/vessels/{mmsi}/risk`, profile, worker |

Distance to coast uses the Natural Earth 1:50m coastline (`models/reference.py`, ~1 km accuracy).

## Risk score

`risk = 1 − Π(1 − wᵢ·sᵢ)` with weights rules 1.0, ml_anomaly 0.6, lane_deviation 0.5, behavioural_rarity 0.4.
Model signals ramp from their calibration p95 (0) to p99.9 (1). Each response lists every signal with its value,
weight, contribution and evidence; unavailable signals say why (e.g. "outside the coverage of all promoted lane
models", "only 2 positions in the last 45 min"). One open high-severity rule anomaly alone gives 0.9 (CRITICAL),
and a medium one gives 0.6 (WARNING).

## Serving

The analytics worker's `ml` job (every 5 min) scores vessels seen in the last 15 min. It writes `risk_scores`
(latest) and `risk_history`, and raises `ml_anomaly` findings when the Isolation Forest passes its calibrated
threshold. API: `GET /vessels/{mmsi}/risk`, `GET /vessels/{mmsi}/similar`,
`GET /vessels/{mmsi}/predict?method=auto|dead_reckoning|kalman|lstm|transformer` (auto = promoted model with the
best test FDE@30; ML predictions carry calibrated p50/p90 radii), `GET /models`, `GET /models/{name}`,
`GET /fleet/lanes?model=lanes_live|lanes_dma`.

## Results (DMA 2026-10-30 / -31 / 11-01, held-out test day)

9.6 M fixes from 3,512 vessels. After live-rate thinning: 155k / 154k / 148k windows (train/calib/test) and
22k / 20k / 18k prediction samples. Training took 14 min on a laptop CPU.

| Model | Test result | Baseline | Gate | Served |
|:---|:---|:---|:---|:---|
| `anomaly_iforest` | AUROC 0.936, AUPRC 0.371, recall 0.42 @ 0.96 % FPR | rules: AUROC 0.680, AUPRC 0.357, recall 0.36 @ 0.02 % FPR | AUPRC > rules: **pass** (narrowly) | yes |
| `lanes_dma` | AUROC 0.751 (offset 0.805, wrong-way 0.696) | density 0.647 (offset 0.794, wrong-way 0.500) | **pass** | yes (Danish waters) |
| `lanes_live` | AUROC 0.668 (offset 0.728, wrong-way 0.609), 9 h of Channel data | density 0.639 (offset 0.779, wrong-way 0.500) | **pass** | yes (English Channel) |
| `similarity_hnsw` | next-window recall@10 0.122; synthetic rarity AUROC 0.917 | random recall@10 0.0005 | **pass** | yes |
| `trajectory_transformer` | FDE@5/15/30/60 = 0.058 / 0.290 / 0.799 / 2.12 nm | Kalman 0.052 / 0.313 / 0.933 / 2.65 | ≥ 5 % better @30 and @60: **pass** (−14.4 %, −19.9 %) | yes (`auto`) |
| `trajectory_lstm` | 0.062 / 0.304 / 0.835 / 2.20 nm | Kalman | **pass** (−10.5 %, −17.0 %) | yes (`method=lstm`) |
| `trajectory_kalman` | 0.052 / 0.313 / 0.933 / 2.65 nm | dead reckoning 0.061 / 0.331 / 0.968 / 2.73 | −3.6 % @30: **fail** | no |
| `risk_fusion` | calibration risk p95 0.19, p99 0.44 | — | thresholds WARNING 0.40, CRITICAL 0.75 | yes |

**Anomaly model vs rules, per synthetic scenario (recall):**

| Scenario | Isolation Forest | Rules |
|:---|:---|:---|
| speed spike | 1.00 | 0.81 |
| zig-zag | 0.90 | 0.00 |
| position jump | 0.19 | 1.00 |
| heading drift | 0.00 | 0.00 |
| loitering (30-min window) | 0.00 | 0.00 |

The model and the rules are complementary, which is why both feed the risk fusion. Neither catches gentle
heading drift. Loitering needs the 2-hour rule (Phase 6), not a 30-min window.

**Prediction per class (FDE@30, Transformer vs dead reckoning):** passenger 1.59 vs 2.38 nm (ferries turning),
cargo 0.59 vs 0.61, tanker 0.67 vs 0.68, fishing 0.55 vs 0.61. Most of the gain is on vessels that turn;
straight-running ships are already near the dead-reckoning floor. Calibrated p90 radii: 0.16 / 0.82 / 2.23 /
5.57 nm at 5/15/30/60 min. These are wide, and honestly so: the error distribution has a heavy tail from turns.

**Trajectory retraining (2026-11-06).** Same three days, but one sample every 5 minutes instead of 15 (65k / 61k /
53k train / calibration / test samples), up to 30 epochs with cosine learning-rate decay and early-stopping
patience 5. The Transformer's calibration error was still falling when the first run stopped at 12 epochs. The
LSTM took 5 min and the Transformer 29 min on a laptop CPU. The test set is three times larger than in the first
run, so compare the two runs by their margin over Kalman on the same samples, not by raw error alone.

### What changed during evaluation (and why)

* **Lane deviation.** The first version measured distance to the clustered lane points only (25k-point HDBSCAN
  subsample) and lost to plain density on offsets. Deviation is now the distance to the nearest
  direction-compatible *training fix*, which keeps density's offset sensitivity and adds wrong-way detection.
  HDBSCAN lanes remain for structure and the map overlay.
* **Ingestion outages.** After a 6.6 h AquaTrace downtime, the Phase 6 gap detector blamed 908 vessels for our
  silence. The worker now detects periods when nothing at all was received: closed gaps that overlap them are
  suppressed, and ongoing silences count only from when reception resumed. A regression test covers this.

## Known limits

* One day each for train/calibration/test, from one region (Denmark). Day-to-day and seasonal drift are not
  measured yet. `models.train` accepts day ranges (`--train 2026-10-01:2026-10-21`); see docs/DATASETS.md.
* Synthetic scenarios are simplified. AUPRC is computed against "normal" test windows that may contain real,
  unlabelled anomalies, so precision is a lower bound.
* `lanes_live` (20261110-081928) was trained on 18.6 h of AISStream data from all regions: 151 lanes in 12 of
  the 15 regions (none yet in the Red Sea, Hormuz or west India, where AISStream has little receiver
  coverage). Spreading the data thinned the English Channel from 33 lanes to 13. Retrain as history
  accumulates, with `--live-hours` set to the span of clean live data:
  `python -m models.train --dsn <url> --train ... --calib ... --test ... --only lanes --live-lanes --live-hours 72`.
* The risk weights are expert-set. Rule signals were 0 on the DMA calibration windows, so the thresholds
  reflect model signals only.
