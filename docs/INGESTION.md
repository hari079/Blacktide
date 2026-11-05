# Live ingestion and storage (Phases 1 and 2)

## Pipeline

```
AISStream WSS ──► receiver ──► bounded queue ──► processor ──► batch writer ──► TimescaleDB
 (subscribe <3s,     (never awaits DB;        (decode → validate,     (COPY → INSERT ON CONFLICT,
  backoff+jitter,     drops + counts when       rejects with reason)    vessel_latest only moves
  idle timeout)       full)                                             forward, static history)
                                                                         │
                                         ingestion_status (every 5 s) ◄──┘──► GET /api/v1/health/ingestion
```

| Module | Role |
|:---|:---|
| `ingest/aisstream_client.py` | Receiver, processor, orchestration, graceful shutdown (`python -m ingest`) |
| `ingest/decode.py` | AISStream JSON → `PositionFix` / `StaticReport` (5 message types) |
| `ingest/validate.py` | Rules below; each increments a metric |
| `ingest/writer.py` | Batched, idempotent writes; retry with backoff on DB outage |
| `ingest/mid.py`, `ingest/shiptypes.py` | MID → flag, ship type → label/class, nav status |
| `config/regions.yaml` | Bounding boxes; `global` needs `INGEST_ALLOW_GLOBAL=true` |
| `db/alembic/versions/0001_baseline.py` | Full Phase 2 schema (plus legacy tables the old API still reads) |

## Validation rules

| Rule | Outcome |
|:---|:---|
| MMSI not 9 digits | reject `invalid_mmsi` |
| lat 91 / lon 181 / missing | reject `position_unavailable` |
| lat ∉ [-90, 90], lon ∉ [-180, 180] | reject `lat_out_of_range` / `lon_out_of_range` |
| (0, 0) | reject `null_island` |
| `time_utc` missing / > now+60 s / > 24 h old | reject `missing_timestamp` / `future_timestamp` / `stale_timestamp` |
| SOG 102.3, COG 360, heading 511, ROT -128 | field → `null`, flag `<field>_not_available` |
| same (mmsi, event_time, lat, lon) | reject `duplicate` (also a DB unique constraint) |
| older than vessel's latest fix, within 1 h | stored with `is_late=true`; never updates `vessel_latest` |
| older than latest by > 1 h | reject `too_late` |
| implied speed > 60 kn (600 kn for SAR aircraft; per-class override) | stored with `suspect_jump=true` and `implied_speed_knots` |
| IMO fails check digit | IMO stored as `null`, flag `imo_invalid` |

Every position row carries `source`, `received_at` and `event_time`. Unknown fields are `null`, never guessed.

## Running

```bash
docker compose up -d postgres
uv run alembic upgrade head
uv run python -m ingest            # Ctrl+C drains the queue and flushes before exit
```

Or the full stack: `docker compose up -d` (postgres → migrate → ingest + api).

Tests (the DB tests need a throwaway database, which they migrate down and up):

```bash
INGEST_TEST_DATABASE_URL=postgresql://ship:ship_dev_password@127.0.0.1:5433/ship_test uv run pytest tests/ingest_tests
```

## Measured results (2026-11-04, 10 min, five default regions)

* 1,624 positions from **832 distinct real vessels**; 1,030 vessels known in total (some sent static data only).
* 478 named, 215 with valid IMO, 449 with a ship class, 273 with destination.
* Messages: PositionReport 1,394 · ShipStaticData 824 · StaticDataReport 283 · Class B 227.
* Rejects: 3 (`invalid_mmsi`), reject rate 0.1 %. Two `suspect_jump` flags. 0 queue drops, 0 reconnects.
* By region: English Channel 779 vessels, Singapore/Malacca 50, Hormuz 3, Suez/Red Sea 0, India west coast 0.
  AISStream's coverage outside NW Europe is thin (see `docs/AUDIT.md` §9).
* 24 h history query for one vessel (8,641 points among 20 vessels): < 200 ms (test-enforced).

## Known gaps

* Singapore/Malacca volume target is not reachable with AISStream coverage alone.
* The reconnect path is tested against a local fake server (drop, idle, outage, upstream error).
  It has not been tested by cutting the real network during a live run.
* The Docker image has not been rebuilt with the new `ingest` service. The compose file
  validates, but `docker compose up` for `migrate`/`ingest` has not been run end to end.
* `ports`/`zones` are empty (seeding is Phase 3/6). `anomalies` and `analytics_snapshots` are created but not yet written.
* Load test (1,500 msg/s) not run yet.
* Legacy `GET /vessels` now serves live `vessel_latest` data. Legacy `GET /metrics/summary`, and the
  Streamlit KPIs built on it, still read `ais_event_clean`, which nothing writes now, so they show zero until
  the Phase 4 `/api/v1` rewrite.
