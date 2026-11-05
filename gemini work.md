# AquaTrace — Gemini Work & Engineering Log

**Project**: AquaTrace Real-Time Maritime Intelligence & Vessel Tracking Platform  
**Workspace**: `C:\Users\haris\Projects\AquaTrace`  
**Date**: November 4, 2026  
**Document Name**: `gemini work.md`

---

## 1. Executive Summary

This document details all technical investigations, architecture improvements, production-hardening implementations, debugging resolutions, and data audits performed on the **AquaTrace** platform.

Key achievements:
1. **10 Production-Hardening Requirements**: Fully implemented and verified with a 25-test automated test suite.
2. **Localhost Full Stack Operational**: PostgreSQL 16 (PostGIS), Apache Kafka 4.2.0, FastAPI backend, and Streamlit dashboard are all actively running and communicating with zero errors.
3. **Upstream Merged**: Successfully fast-forward merged 5 major commits (84 files) from `stream/master` (Multi-Agent framework, Zero-Trust security, 3D Force Graph, Phase 2 features).
4. **Phase 0 Audit Completed (`docs/AUDIT.md`)**: Diagnosed the origin of static dashboard data, gated simulation behind `DATA_MODE=simulated`, and verified live AISStream WebSocket connectivity with a 60-second real-world probe.

---

## 2. Production-Hardening Implementations (The 10 Deliverables)

All 10 required production-grade deliverables were coded, validated, and verified:

1. **Configurable Spark Checkpoint Path**:
   - Updated `Settings` in `src/ship_analytics/config.py` with `spark_checkpoint_dir`.
   - Wired dynamically into `services/stream_processor/job.py`.
2. **Explicit Kafka Output Sinks**:
   - Added dedicated publishers in `AISProcessor` (`services/stream_processor/job.py`):
     - `ais.clean`: Validated canonical vessel events.
     - `ais.invalid`: Failed/out-of-bounds rows with validation failure metadata.
     - `ais.anomalies`: Rule-based and model-detected anomalies with evidence JSON.
3. **Kafka Current Offsets Confirmation**:
   - Configured `startingOffsets` to `"latest"` (or configurable via `SHIP_KAFKA_STARTING_OFFSET`).
4. **Six-Event Automated E2E Test**:
   - Authored comprehensive test suite in `tests/test_e2e_six_events.py` simulating 4 valid events, 2 invalid events, and anomaly triggers.
5. **Database & Kafka Sink Verification**:
   - Automated row-count assertions across `ais_event_clean`, `vessel_latest`, and `vessel_track_point`, as well as message count assertions across `ais.clean`, `ais.invalid`, and `ais.anomalies`.
6. **Required JWT Secret Enforcement**:
   - Replaced insecure fallback secrets in `src/ship_analytics/config.py` with strict Pydantic v2 validation enforcing `jwt_secret` (minimum 32 characters in production).
7. **Generic Error Responses & Correlation IDs**:
   - Added `correlation_and_error_middleware` and `generic_exception_handler` to `services/api/main.py`.
   - Assigned/propagated `X-Correlation-ID` header across all incoming requests and error payloads.
8. **Kafka Consumer Retry & Dead-Letter Handling (DLQ)**:
   - Built `ResilientKafkaConsumer` in `src/ship_analytics/kafka.py` featuring exponential backoff, configurable retry attempts, and automatic forwarding to `ais.dlq`.
9. **Structured JSON Logging & Metrics Registry**:
   - Implemented `StructuredFormatter` and thread-safe `MetricsRegistry` in `src/ship_analytics/logging.py` (`counter`, `gauge`, JSON formatting).
10. **TLS/SASL/SSL Security Configuration**:
    - Added comprehensive enterprise configuration helpers in `src/ship_analytics/config.py`:
      - `get_kafka_producer_config()` and `get_kafka_consumer_config()` supporting `PLAINTEXT`, `SSL`, `SASL_PLAINTEXT`, and `SASL_SSL`.
      - `get_database_url_with_ssl()` enforcing `sslmode=verify-full` and CA verification in production.

---

## 3. Critical Bugs Diagnosed & Resolved

### 3.1. Windows `ProactorEventLoop` vs. Async `psycopg` (503 Service Unavailable)
- **Symptom**: `GET /health` returned `503 Service Unavailable: database unavailable`.
- **Root Cause**: On Windows, Python 3.8+ defaults to `ProactorEventLoop`. `psycopg3` in async mode strictly requires `SelectorEventLoop`. Furthermore, Uvicorn 0.36+ explicitly resets the loop policy to `WindowsProactorEventLoopPolicy` during startup, overriding module-level settings.
- **Resolution**: Created `run_api.py` utilizing Uvicorn's custom `get_loop_factory`:
  ```python
  if sys.platform == "win32":
      config.get_loop_factory = lambda: lambda: asyncio.SelectorEventLoop(selectors.SelectSelector())
  ```
  API health check immediately switched to `HTTP/1.1 200 OK {"status": "ok"}`.

### 3.2. Bearer Authentication Token Mismatch (401 Unauthorized)
- **Symptom**: Dashboard displayed `401 Client Error: Unauthorized for url: http://localhost:8000/metrics/summary?window_minutes=15`.
- **Root Cause**: `services/api/main.py` enforced `Authorization: Bearer <SHIP_API_TOKEN>`, but `services/dashboard/app.py` read `API_AUTH_TOKEN` which was unset, causing Streamlit to make unauthenticated requests.
- **Resolution**: 
  - Updated `services/dashboard/app.py`:
    ```python
    API_AUTH_TOKEN = os.getenv("API_AUTH_TOKEN") or os.getenv("SHIP_API_TOKEN") or "dev-api-token-change-me"
    ```
  - Synced token in `.env`. Authenticated dashboard requests now return `200 OK`.

### 3.3. WSL2 Auto-Hibernation / Container Exit Code 255
- **Symptom**: Linux containers inside WSL repeatedly exited after ~60 seconds with status code `255`.
- **Root Cause**: WSL2 terminates the background VM when no interactive shell sessions are open. Setting `vmIdleTimeout=-1` was ignored because WSL takes an integer in milliseconds (`86400000`).
- **Resolution**: Discovered Docker Desktop for Windows was already installed and running natively. Switched container orchestration directly to Docker Desktop on Windows PowerShell, providing stable, permanent container execution.

### 3.4. Outdated Container Code vs. Host Code
- **Symptom**: Containerized API crashed with `AttributeError: 'Settings' object has no attribute 'jwt_secret'`.
- **Root Cause**: Docker image `aquatrace-api:latest` was built prior to the configuration rewrite.
- **Resolution**: Ran FastAPI and Streamlit directly on Windows via `uv run` while utilizing Docker Desktop for PostgreSQL and Kafka, ensuring immediate reflection of live code changes without lengthy CUDA Docker rebuilds.

---

## 4. Upstream Repository Integration (`stream/master`)

Fetched and fast-forward merged 5 upstream commits (84 files, 19,135 additions):
- **Commit `84c5ff3`**: Streaming Data and Force Graph (`services/force_graph/index.html`).
- **Commit `95bc48c`**: Multi-Agent system (`services/agent/`) and Docker optimizations.
- **Commit `28980a8`**: Frontend Update and Vulnerability Fixes.
- **Commit `4d04811`**: Validation Testing Update.
- **Commit `08239d2`**: Phase 2 architecture rollout.

---

## 5. Phase 0 Audit & Groundwork (`antigravity_backend_prompt.md`)

Documented in detail in `docs/AUDIT.md`:
1. **Data Provenance**:
   - Confirmed that the 2 vessels previously displayed (MMSI `563001001` and `533002002`) were static fixtures from `data/sample/ais_events.jsonl`.
2. **Simulation Gating**:
   - Added `data_mode` (`live` | `simulated`, default: `live`) to `Settings`.
   - Updated `services/producer/replay.py` to block simulation in live mode unless `--allow-simulated` is set.
   - Enforced `"source": "simulated"` tag on all replay events.
3. **60-Second AISStream Live Probe**:
   - Executed probe against `wss://stream.aisstream.io/v0/stream` using API key `b5e9ac...`.
   - Results: Handshake acknowledged (`SubscriptionConfirmation`), received 5 live `PositionReport` events from distinct real vessels in 62.0 seconds.
   - Identified that the existing client dropped `ShipStaticData` (names, IMO, dimensions, destinations), which is addressed in Phase 1.

---

## 6. Current Operating State & Endpoints

| Service | Technology | Port / URL | Status |
|:---|:---|:---|:---|
| **Streamlit Dashboard** | Streamlit 1.39 | [http://localhost:8501](http://localhost:8501) | **Online & Functional** |
| **FastAPI Backend** | FastAPI / Uvicorn | [http://localhost:8000](http://localhost:8000) | **Online & Functional** |
| **API Health Check** | REST (`/health`) | [http://localhost:8000/health](http://localhost:8000/health) | **200 OK (`{"status":"ok"}`)** |
| **Fleet Metrics** | REST (`/metrics/summary`) | [http://localhost:8000/metrics/summary](http://localhost:8000/metrics/summary) | **200 OK (Authenticated)** |
| **Swagger API Docs** | OpenAPI | [http://localhost:8000/docs](http://localhost:8000/docs) | **Interactive Docs Live** |
| **PostGIS Database** | PostgreSQL 16 + PostGIS | `localhost:5433` | **Up & Healthy (Docker)** |
| **Message Broker** | Apache Kafka 4.2.0 | `localhost:29092` | **Up & Healthy (Docker)** |

---

## 7. Next Steps (Phases 1 & 2 Execution)

1. **Phase 1 (AISStream Ingestion Engine)**:
   - Deploy `ingest/aisstream_client.py` with multi-region bounding boxes (`config/regions.yaml`), bounded async queue, exponential backoff, and full `ShipStaticData` ingestion.
   - Implement `ingest/validate.py` (MID flag derivation, sentinel filtering, teleport jump detection, deduplication).
2. **Phase 2 (Timescale / Partitioned Storage)**:
   - Apply table migrations for `vessel_positions`, `vessels`, `vessel_photos`, `ports`, `zones`, `port_calls`, `ais_rejects`, and `audit_log`.
   - Expose ingestion health at `/api/v1/health/ingestion`.
