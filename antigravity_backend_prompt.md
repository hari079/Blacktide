# ANTIGRAVITY PROMPT — AquaTrace Maritime Intelligence Backend

Paste everything below into Antigravity. Work phase by phase. Do not move to the next phase until the acceptance checks of the current one pass.

---

## 0. ROLE AND GOAL

You are the lead backend engineer for **AquaTrace**, a real-time maritime intelligence and vessel tracking platform. Improve the existing backend in this workspace (FastAPI-style service on `http://localhost:8000`, currently feeding a Streamlit dashboard) into a reliable, production-shaped system that:

1. Ingests **live AIS data from AISStream** (https://aisstream.io) continuously and reliably.
2. Stores **full historical vessel data** (positions + static/voyage data).
3. Serves **REST + WebSocket APIs** that a separate **Bolt-built React frontend** will consume.
4. Provides **tracking and analytics** well beyond a basic dashboard: route history, port calls, stops, AIS gaps, loitering, speed/course anomalies, trajectory prediction, vessel comparison, explainable risk scoring.

Reference for ambition: the open-source NaviSight project (github.com/Korunil/navisight) is an offline research prototype (Transformer embeddings, HNSW similarity search, risk score 0 to 1, NOMINAL/WARNING/CRITICAL, counterfactual threat simulation, explainable risk attribution, Streamlit UI). AquaTrace must match that analytical depth **and** add live ingestion, history, a real API and a proper frontend. Do not copy its code; reimplement the ideas.

## 1. CURRENT STATE (observed from the running app, treat as bugs to verify)

- The dashboard shows only **2 vessels**: MMSI `563001001` and `533002002`, both in the Singapore Strait with suspiciously round numbers, "Events (15 min) = 1", "Active vessels = 1".
- These look like **seeded or simulated test data, not live AISStream data**. Real AIS feeds produce hundreds to thousands of vessels per region.
- The bar chart under "Fleet activity" has garbled/empty axis labels.
- No vessel photos, no vessel profile, no real route analytics, no static data (IMO, name, flag, dimensions, destination).
- The UI is Streamlit; the new UI will be a separate React app, so the backend must be a clean API-first service.

## 2. NON-NEGOTIABLE RULES

- **Never fabricate data.** No random or seeded vessels in any production path. If a field is unknown, return `null`. If a demo/simulator mode exists it must be behind `DATA_MODE=simulated`, clearly labelled in every API response (`"source": "simulated"`), and off by default.
- **Every record carries provenance**: `source` (`aisstream` | `simulated` | `derived`), `received_at`, and for derived metrics the method and window used.
- **Every anomaly/risk output must be explainable**: it must list the evidence rows (timestamps, positions, values) and the rule or model that produced it. No bare scores.
- The AISStream API key lives only in server environment variables. Never expose it to the frontend, logs or API responses.
- Python 3.11+, type hints, pydantic v2 models, async I/O, structured JSON logging, ruff + mypy clean, pytest for everything.

## 3. PHASE 0 — AUDIT (do first, report before changing things)

1. Read the existing codebase. Produce `docs/AUDIT.md`: module map, how data currently gets into the DB, where the 2 test vessels come from, dead code, schema, config handling.
2. Find and **remove or gate** any seeding/simulation code behind `DATA_MODE=simulated`.
3. Check whether the AISStream connection exists and works. Log what it receives for 60 seconds and report message counts per type.
4. List what you will keep, rewrite, delete.

Acceptance: `docs/AUDIT.md` exists and states clearly whether current data is live or simulated.

## 4. PHASE 1 — AISSTREAM INGESTION (the most important phase)

AISStream details (verify against https://aisstream.io/documentation before coding; the service is beta and may change):
- WebSocket endpoint: `wss://stream.aisstream.io/v0/stream`
- After connecting, you must send a JSON subscription message promptly (within a few seconds) containing `APIKey`, `BoundingBoxes` (list of `[[lat_min, lon_min],[lat_max, lon_max]]`), and optionally `FiltersShipMMSI` (limited count) and `FilterMessageTypes`.
- Each message has `MessageType`, `Message` (payload keyed by type) and `MetaData` (`MMSI`, `ShipName`, `latitude`, `longitude`, `time_utc`).
- Subscribe to at least: `PositionReport`, `StandardClassBPositionReport`, `ExtendedClassBPositionReport`, `ShipStaticData`, `StaticDataReport`. Optionally `BaseStationReport` and `AidsToNavigationReport` later.
- `ShipStaticData` carries IMO number, call sign, name, ship type code, dimensions (A/B/C/D offsets), draught, destination, ETA.

Build `ingest/aisstream_client.py`:
- Async WebSocket client with **automatic reconnect, exponential backoff with jitter**, heartbeat/idle-timeout detection (no messages for N seconds triggers reconnect), graceful shutdown.
- **Config-driven bounding boxes** in `config/regions.yaml` (start with: Singapore Strait/Malacca, Strait of Hormuz, English Channel, Suez/Red Sea, Indian Ocean west coast of India, plus a "global" option guarded by a flag because of volume).
- Bounded `asyncio.Queue` between receiver and writer with **back-pressure and drop counters**. The receiver must never block on the database.
- **Batch writer**: flush every N records or T seconds, using `COPY` or `executemany`. Idempotent writes.
- **Validation and normalisation layer** (`ingest/validate.py`), each rule increments a metric and stores rejects in `ais_rejects` with reason:
  - MMSI must be 9 digits; flag MID (first 3 digits) to derive flag country via the MID table.
  - Lat in [-90, 90], lon in [-180, 180]; AIS "not available" sentinels: lat 91, lon 181, SOG 102.3, COG 360, heading 511, ROT -128 become `null`.
  - Reject (0,0) "null island" positions.
  - Timestamps: parse `time_utc`, reject future timestamps (> now + 60 s) and absurdly old ones; keep both `event_time` and `received_at`.
  - Deduplicate on `(mmsi, event_time, lat, lon)`.
  - Out-of-order tolerance window; late data is stored but does not overwrite "latest position".
  - **Teleport/spoof check**: implied speed between consecutive fixes above 60 kn (configurable by vessel class) is flagged `suspect_jump=true`, stored, not dropped.
- Maintain `vessel_latest` (one row per MMSI, upserted) for fast map queries.
- Expose ingestion metrics: messages/sec per type, reject rate by reason, queue depth, last message age, reconnect count, active vessels in last 5/15/60 min. Endpoint `GET /api/v1/health/ingestion`.

Acceptance: running 10 minutes on the Singapore + Malacca box yields hundreds of distinct real MMSIs; reject rate and message rates are visible at `/api/v1/health/ingestion`; killing the network and restoring it reconnects automatically with no data loss beyond the outage.

## 5. PHASE 2 — STORAGE

Use **PostgreSQL + PostGIS + TimescaleDB** via `docker-compose.yml` (db, api, optional pgadmin). Use Alembic migrations. Do not use SQLite or CSV for history.

Tables (adjust names to existing conventions, keep the shape):
- `vessel_positions` (hypertable on `event_time`): `mmsi, event_time, received_at, geom geography(Point,4326), lat, lon, sog, cog, heading, rot, nav_status, msg_type, suspect_jump, source`. Index on `(mmsi, event_time DESC)` and GiST on `geom`. Compression policy after 7 days, retention configurable.
- `vessels` (static/enriched): `mmsi PK, imo, name, call_sign, ship_type_code, ship_type_label, vessel_class (cargo|tanker|passenger|fishing|tug|military|pleasure|sar|other), flag_country, flag_mid, length_m, beam_m, draught_m, destination, eta, first_seen, last_seen, static_updated_at, photo_id`.
- `vessel_latest`: latest position + status per MMSI (upserted).
- `vessel_photos`: `id, mmsi, imo, url, thumbnail_url, source, license, attribution, fetched_at, verified` (see Phase 3).
- `voyages`/`port_calls`: `id, mmsi, port_id, arrival, departure, dwell_minutes`.
- `ports` and `zones`: polygons (ports, anchorages, choke points, EEZ-ish areas). Seed from open data (e.g. World Port Index / Natural Earth) with provenance.
- `anomalies`: `id, mmsi, type, severity, score, detected_at, window_start, window_end, evidence jsonb, method, status`.
- `analytics_snapshots`: cached per-vessel metrics with `computed_at` and `window`.
- `ais_rejects`, `audit_log` (append-only).

Provide a retention/aggregation job: continuous aggregates for 1-min and 1-hour traffic density and per-vessel track simplification (Douglas-Peucker or `ST_SimplifyPreserveTopology`) so long routes stay fast to render.

Acceptance: history query for one vessel over 24 h returns in under 200 ms; migrations run clean from empty DB.

## 6. PHASE 3 — VESSEL ENRICHMENT AND PHOTOS

AISStream gives **no photos and no IMO details unless the vessel broadcasts ShipStaticData**. Build an enrichment pipeline that is honest about this:

- Decode `ship_type_code` into label and class (30 fishing, 31/32 towing, 35 military, 36 sailing, 37 pleasure craft, 50 pilot, 51 SAR, 52 tug, 55 law enforcement, 60-69 passenger, 70-79 cargo, 80-89 tanker, etc.). Decode `nav_status` 0-15.
- Compute length/beam from dimension offsets (`A+B`, `C+D`).
- Flag from MMSI MID table.
- **Photos**: build a pluggable `PhotoProvider` interface with these providers, in order, and cache results in `vessel_photos` and on disk/object storage:
  1. Operator-supplied/licensed images in `data/photos/{imo|mmsi}.jpg` (highest priority).
  2. **Wikimedia Commons / Wikidata** lookup by IMO or vessel name (store license + attribution; display attribution in API).
  3. Fallback: a **type-based silhouette** (cargo, tanker, container, passenger, fishing, tug, naval, sailing, unknown) served from `/api/v1/assets/silhouettes/{class}.svg`.
- **Do not scrape MarineTraffic, VesselFinder or similar** (terms of service). If the operator later buys a licensed vessel-photo/registry API, it plugs in as another provider.
- Military/naval vessels: most warships do not broadcast AIS, and those that do often limit data. Show only what is broadcast plus public-source info (Wikipedia/Wikidata class, pennant number when public). Never infer or claim identity or position of vessels that are not broadcasting. Label such records `"information_level": "limited"`.
- API always returns `photo: {url, thumbnail_url, source, license, attribution, is_placeholder}`; `is_placeholder=true` for silhouettes so the UI can say "illustrative image".

## 7. PHASE 4 — REST API (`/api/v1`, OpenAPI documented, versioned, paginated)

All responses include `meta: {source, generated_at, data_age_seconds}`. Use cursor pagination. Enable CORS via env `CORS_ORIGINS` (the Bolt app is hosted on a different origin).

Core:
- `GET /vessels` filters: `bbox`, `type`, `class`, `flag`, `min_sog`, `max_sog`, `nav_status`, `seen_within_minutes`, `q` (name/MMSI/IMO search), `has_anomaly`, sort and paging. Returns lightweight records for map and table.
- `GET /vessels/{mmsi}` full profile: identity (MMSI, IMO, name, call sign, flag, type/class), dimensions, current position and kinematics, nav status, destination/ETA, first/last seen, photo object, information level, current risk summary, data-quality score.
- `GET /vessels/{mmsi}/track?from&to&simplify=&max_points=` GeoJSON LineString + per-point properties (time, sog, cog).
- `GET /vessels/{mmsi}/history` raw positions paginated; `GET /vessels/{mmsi}/static-history` for changes in destination/name/etc.
- `GET /vessels/{mmsi}/analytics?window=24h|7d|30d` returns: distance travelled, avg/max speed, speed histogram, time-at-anchor/moored/underway, stop events, port calls, AIS gap list (silence > threshold with start/end/last-known-position), course-change stats, route straightness index, loitering events, anchorage dwell, destination changes, data-completeness score.
- `GET /vessels/{mmsi}/predict?horizon_minutes=` predicted track with uncertainty cone, method named in response (baseline: dead reckoning/constant-turn + Kalman filter first; learned models in Phase 7).
- `GET /vessels/{mmsi}/anomalies`, `GET /vessels/{mmsi}/similar` (behavioural neighbours, Phase 7).
- `GET /vessels/compare?mmsi=A&mmsi=B[&mmsi=C]&window=` side-by-side metrics, tracks and speed series on a common time axis, plus closest-approach events between the vessels (CPA/TCPA, encounters, rendezvous detection).
- `GET /fleet/summary?bbox&window` KPIs: active vessels, messages/min, mean speed, class breakdown, anomaly counts, top destinations, coverage health.
- `GET /fleet/density?bbox&resolution&window` grid/hex traffic density (GeoJSON) for heatmaps.
- `GET /ports`, `GET /ports/{id}/activity` (arrivals, departures, congestion, average dwell, vessels currently inside).
- `GET /zones`, `GET /zones/{id}/events` (entries/exits) and `POST /zones` for user geofences + alert rules.
- `GET /anomalies` global feed with filters (type, severity, time, bbox). `GET /anomalies/{id}` with full evidence.
- `GET /search?q=` across name, MMSI, IMO, call sign, destination.
- `POST /investigations` (question or MMSI + window) returns a structured report (see Phase 8). `GET /investigations/{id}`, `GET /investigations/{id}/export?format=pdf|json`.
- `GET /health`, `GET /health/ingestion`, `GET /metrics` (Prometheus).

Auth: JWT bearer (access + refresh), roles `viewer|analyst|admin`. In dev, allow `AUTH_MODE=disabled`. Rate limits per token. Pydantic response models for everything, with example payloads in OpenAPI so the Bolt frontend can be generated against them. Export `openapi.json` and a generated TypeScript types file `contracts/api-types.ts`.

## 8. PHASE 5 — WEBSOCKET (live updates)

`WS /ws/v1/stream?token=`:
- Client sends `{"type":"subscribe","bbox":[[lat,lon],[lat,lon]],"filters":{"class":["tanker"],"mmsi":[...]}, "zoom":N}`; may update or unsubscribe at any time.
- Server sends one `snapshot` message then incremental `delta` messages:
  `{"type":"delta","seq":123,"ts":"...","updates":[{"mmsi","lat","lon","sog","cog","heading","nav_status","event_time"}],"removed":[mmsi...],"anomalies":[...]}`
- **Throttle and batch**: coalesce updates per vessel (max 1 update per vessel per 2 s), send batches every 1 s, cap payload size, and reduce detail when zoomed out (cluster counts server-side or send only deltas for visible bbox).
- Also push: `anomaly_created`, `zone_event`, `ingestion_status` messages.
- Heartbeat ping/pong, `seq` numbers so the client can detect gaps and request resync.
- Fan-out through an in-process pub/sub now; design the publisher interface so it can be swapped for Redis/Kafka later (the full architecture uses Apache Kafka between agents; do not add Kafka yet, but keep an `EventBus` abstraction with `publish(topic, event)` and `subscribe(topic)`).

## 9. PHASE 6 — ANALYTICS ENGINE (deterministic, explainable, tested)

Implement as pure functions over trajectories in `analytics/`, each returning values plus evidence:
- Trajectory cleaning (drop duplicates, smooth jitter, resample to fixed intervals for ML).
- Segmentation into voyages, stops (SOG < 0.5 kn for > X min), anchorages vs moorings (nav status + zone), port calls.
- **AIS gap / "going dark" detection**: silence longer than expected for the vessel's class and area; record last-known position, resume position, implied speed across gap.
- **Loitering** (circling or low net displacement over long time), **speed anomalies** (sudden acceleration, implausible speed for class), **course anomalies** (reversals, zig-zag), **spoofing indicators** (teleport jumps, position vs destination inconsistency, identity change MMSI/IMO/name mid-stream).
- **Rendezvous / ship-to-ship encounter** detection (two vessels within distance D at low speed for time T, outside port), CPA/TCPA collision risk metrics.
- **Zone events**: entry/exit/dwell for ports, anchorages, chokepoints, user geofences.
- Per-class baselines (speed distribution, typical routes) computed from history so "normal" is relative to vessel class and area, not global thresholds. Store baselines with sample size; refuse to flag anomalies when sample size is too small and say so.
- Run analytics incrementally: a scheduler computes rolling metrics for vessels active in the last hour; heavy jobs run in a worker process, never in the API request path.

## 10. PHASE 7 — ML LAYER (only after Phases 1-6 are stable and tested)

Build behind a `models/` interface with versioned artifacts and model cards:
- **Anomaly detection**: Isolation Forest on engineered window features (speed, accel, turn rate, jerk, distance to coast/port, time of day, class) as the first model; compare against simple rules.
- **Route clustering**: DBSCAN/HDBSCAN on simplified trajectories to learn common lanes; per-vessel "deviation from lane" score.
- **Trajectory prediction**: start with Kalman/constant-velocity baseline, then LSTM and Transformer; always report error against the baseline (ADE/FDE at 5/15/30/60 min).
- **Behavioural similarity** (NaviSight-inspired): fixed-length window embeddings stored in an ANN index (hnswlib), cohort-gated by vessel class, powering `/vessels/{mmsi}/similar` and "nearest historical behaviours" evidence.
- Train/evaluate on NOAA and Danish Maritime Authority AIS datasets with a **strict chronological split** (train / calibration / test), calibrate thresholds on the calibration period, report AUROC/AUPRC/precision/recall. Inject synthetic scenarios (loitering, coastal creep, heading drift, AIS gap) for validation only, tagged `synthetic=true`, never shown as real events.
- Final **risk score 0-1** with levels NOMINAL / WARNING / CRITICAL, fused from rule signals and model signals, each contribution listed in the response.

## 11. PHASE 8 — INVESTIGATION AND VALIDATION AGENTS (after ML)

Implement the agent pipeline as separate modules communicating via the `EventBus` (Kafka-ready): Orchestrator, Data Quality, Analytics/Prediction, Route Intelligence, Investigation, Explainability, Validator, Reporting.
- Investigation answers must be **grounded in tool calls to the analytics/DB layer**; the LLM never invents positions, times or counts.
- **Validator Agent** is independent: it re-queries the DB for every claim in a draft report (counts, timestamps, positions, vessel identity), checks citations/evidence IDs exist, and blocks release on mismatch. Report contains an evidence table and a validation status.
- Security: zero-trust between agents (signed messages), JWT on APIs, append-only audit log with hash chaining, circuit breakers on external calls, per-agent resource quotas/timeouts.

## 12. VALIDATION AND TESTING (continuous, from Phase 1 onward)

- Unit tests for each validation rule and analytics function with hand-built trajectories.
- Replay tests: record 1 hour of real AISStream traffic to `tests/fixtures/*.jsonl` and replay through the pipeline; assert counts, rejects and outputs are deterministic.
- Property tests (hypothesis) for coordinate/speed sanitisation and track simplification.
- Contract tests: every endpoint validated against its pydantic model; OpenAPI diff check in CI to catch breaking changes the Bolt app would feel.
- Data-quality dashboard endpoint: per-vessel completeness, update-interval statistics, % suspect jumps.
- Load test: 1,500 msgs/s ingestion and 200 concurrent WebSocket clients without growing queue depth.
- ML: model cards, chronological evaluation, regression test that models beat the baseline before promotion.

## 13. DELIVERY, CONFIG AND FRONTEND INTEGRATION

- `.env.example`: `AISSTREAM_API_KEY, DATABASE_URL, DATA_MODE, REGIONS_FILE, CORS_ORIGINS, JWT_SECRET, AUTH_MODE, PHOTO_CACHE_DIR, LOG_LEVEL`.
- `docker-compose up` brings up DB + API + worker + ingestion. `make dev`, `make test`, `make replay`.
- **Bolt runs in a browser sandbox and cannot reach `localhost`.** Provide a one-command way to expose the API over HTTPS/WSS (Cloudflare Tunnel or ngrok instructions) or deploy instructions (Render/Fly/Railway), and document the two env vars the frontend needs: `VITE_API_BASE_URL` and `VITE_WS_URL`.
- Keep Streamlit only as an optional internal debug view under `/debug`; the product UI is the React app.
- Write `docs/API.md` with example requests/responses, `docs/ARCHITECTURE.md`, `docs/VALIDATION.md`.

## 14. ORDER OF WORK AND DEFINITION OF DONE

1. Phase 0 audit report.
2. Phases 1 and 2 together (ingestion + storage). Show me real vessel counts and rates.
3. Phase 3 (enrichment, photos) and Phase 4 (REST) with OpenAPI + TypeScript types so the Bolt frontend can start against real data.
4. Phase 5 (WebSocket).
5. Phase 6 analytics.
6. Phase 7 ML, Phase 8 agents, full validation suite.

After each phase, report: what was built, tests added and passing, sample real responses (trimmed), known gaps. Ask before making architectural changes that deviate from this prompt.
