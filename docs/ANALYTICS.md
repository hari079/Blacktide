# Analytics engine (Phase 6)

Deterministic, explainable analytics over AIS trajectories. Pure functions live in `analytics/`;
the scheduled worker (`python -m analytics.worker`, compose service `analytics-worker`) runs them
incrementally and writes results the API serves. Nothing heavy runs in the API request path. The
`/vessels/{mmsi}/analytics` endpoint uses the same code and is normally a cache hit on the worker's snapshot.

## Principles

* **Every finding is explained.** `anomalies.evidence` always holds a `summary`, the `rule` with its
  thresholds, the evidence fixes (time, position, SOG/COG), and, when a baseline was used, the baseline's
  scope and sample size. A DB constraint rejects empty evidence.
* **Normal is relative to class and area.** Baselines are computed per vessel class (and per region,
  falling back to the class across all regions, never to another class).
* **Refuse rather than guess.** Below the minimum sample a detector does not flag. It records a
  suppression with the reason, and `GET /api/v1/analytics/status` reports suppressions by reason.
* **Coverage-aware.** AISStream is volunteer terrestrial reception, so silence is usually missing
  coverage. Gaps are only flagged when other vessels were received near the last position during the
  silence and the vessel was not at the edge of the subscribed area.
* **Idempotent.** Findings have a `dedupe_key`; re-scans refresh evidence and window but keep analyst triage.

## Pipeline per vessel (every minute, vessels with new positions)

1. **Clean** (`analytics/cleaning.py`): drop duplicate timestamps; remove isolated spikes (A→B and B→C
   implausible but A→C plausible; removed fixes are reported); median-filter jitter in stationary runs.
   `resample_fixed()` produces fixed-interval series for ML, with `None` where unobserved.
2. **Analyze** (`analytics/trajectory.py`): distance, speeds, histogram, time by nav state, stops, gaps,
   course changes, straightness, loitering, completeness.
3. **Classify stops and segment** (`analytics/segmentation.py`): moored (nav 5, or stationary in a port area),
   at anchor (nav 1, or inside an anchorage zone), otherwise stopped, with the basis recorded. Port calls
   are stops inside port polygons. Voyages run between port calls (or are split by > 6 h silence);
   `complete` only when both ends are port calls.
4. **Detect** (`analytics/detectors.py`) and store findings, port calls (`port_calls`), voyages (`voyages`)
   and the 24 h snapshot (`analytics_snapshots`).

## Detectors

| Type | Rule | Needs baseline | Main suppressions |
|:---|:---|:---|:---|
| `ais_gap` | silence > max(30 min, 3 × p99 reporting interval for class/area). Also flags ongoing silences (`evidence.ongoing`) | `report_interval_s` (n ≥ 500, ≥ 20 vessels) | no other vessel received within 20 nm (coverage outage); last fix within 15 nm of the subscription edge; at anchor/moored |
| `position_jump` | implied speed between consecutive fixes above the ingest jump threshold (60 kn; 600 kn SAR aircraft) | no | — |
| `mmsi_collision` | ≥ 4 jumps with median jump > 20 nm: two transmitters share the MMSI, or one is spoofed | no | — |
| `speed_implausible` | SOG above the physical class cap (cargo 35, tanker 30, fishing 35, tug 25 kn) | no | — |
| `speed_unusual_for_class` | SOG > max(1.25 × p99.9, 1.5 × p99) of class/area for ≥ 2 min | `sog_underway_knots` (n ≥ 500, ≥ 20 vessels) | insufficient sample |
| `sudden_speed_change` | ΔSOG ≥ 8 kn at ≥ 10 kn/min (cargo, tanker) | no | — |
| `course_reversal` | ΔCOG ≥ 150° within 10 min at > 5 kn (cargo, tanker; ferries shuttle by design) | no | — |
| `zigzag` | ≥ 4 sharp (≥ 30°) alternating turns in 30 min, rate above class p99 | `sharp_turns_per_hour` (n ≥ 100, ≥ 20 vessels) | insufficient sample |
| `loitering` | ≥ 2 h within 1 nm, mean SOG ≥ 1 kn, not anchored/moored/fishing status; not fishing/pleasure/tug/SAR/military class | no | inside a port or anchorage |
| `identity_change` | name / IMO / call sign / type differs between consecutive static reports of the same message type | no | — |
| `imo_conflict` | the same IMO from different MMSIs ≥ 10 nm apart within 1 h | no | — |
| `destination_inconsistency` | ≥ 20 nm travelled in 3 h, ≥ 80 % of it away from an unambiguously matched destination port, now > 50 nm from it | no | destination not matched to a unique port name |
| `rendezvous` | two vessels < 0.5 nm, both < 3 kn, ≥ 30 min, outside ports/anchorages; both ≥ 50 m with known class; not tug/SAR/pleasure/military/fishing | no | class/size unknown or small craft; inside port/anchorage |
| `collision_risk` | CPA < 0.25 nm, 0 < TCPA ≤ 15 min, both ≥ 3 kn and ≥ 50 m, fixes ≤ 2 min apart | no | size unknown/small craft; stale fixes; both inside port |
| `zone_alert`, `zone_dwell` | geofence `alert_rules`: `{"on": ["entry","exit"], "classes": [...], "severity": "...", "max_dwell_min": N}` | no | — |

Severity is `info`/`low`/`medium`/`high`. `score` is 0–1 within a detector (for sorting); the fused
cross-detector risk score is Phase 7.

## Baselines

`baselines` table, recomputed every 30 min from the last 7 days (`aisstream` source only):

* `sog_underway_knots`: SOG when ≥ 1 kn, excluding suspect jumps.
* `report_interval_s`: time between consecutive fixes per vessel (< 6 h).
* `sharp_turns_per_hour`: turns ≥ 30° per vessel-hour while > 5 kn.
* `class_density`: positions per class on a 0.1° grid ("typical routes"; used for lane deviation in Phase 7).

`GET /api/v1/analytics/baselines` lists them with `usable` (meets the minimum sample).

## Worker jobs

| Job | Every | Does |
|:---|:---|:---|
| `baselines` | 30 min | baselines + class density |
| `vessels` | 1 min | per-vessel pipeline above for vessels with new positions |
| `dark` | 5 min | ongoing silences |
| `pairs` | 1 min | collision risk (latest positions within 3 nm), rendezvous (slow pairs within 0.5 nm in ≥ 3 ten-minute buckets of the last 3 h) |
| `fleet` | 5 min | IMO conflicts |
| `zones` | 1 min | geofence rules |

Each run is logged in `analytics_runs` (findings created, suppressions by reason, errors). One failing
job does not stop the others.

## API

* `GET /api/v1/anomalies`, `GET /api/v1/anomalies/{id}` (feed with evidence), `POST /api/v1/anomalies/{id}/status`
  (`open|acknowledged|dismissed|confirmed` + note; analyst role; written to the audit log).
* `GET /api/v1/vessels/{mmsi}/voyages`, `GET /api/v1/vessels/{mmsi}/port-calls`.
* `GET /api/v1/analytics/status`, `GET /api/v1/analytics/baselines`.
* New anomalies reach WebSocket clients as `anomaly_created` within about 2 s of being written.

## Known limits

* Reporting interval through AISStream is about 3–4 min per ship (median), not the 2–10 s a ship transmits.
  CPA/TCPA and acceleration rules are therefore conservative and fire rarely.
* Port areas are 3 km buffers around Natural Earth port points. Large or river ports (London, Paris, Rotterdam)
  are only partly covered, which is why small-craft rules are size-gated. Real port and anchorage polygons
  can be loaded as `zones` (kind `port`/`anchorage`) and are used immediately.
* No coastline/land mask yet: a vessel inland on a river is treated as at sea.
* No fairway/TSS context: in the first live hour, all 4 `collision_risk` findings were real close-quarters
  geometry in the Thames estuary approach channel (an overtaking at 0.18 nm, reciprocal passing at 0.1 nm),
  which is routine in a narrow buoyed channel. Lane context from charts or Phase 7 route clustering is
  needed to separate routine channel passing from genuine risk; until then treat these as "close quarters".
