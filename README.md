# Blacktide

**Real-time maritime intelligence on open AIS data.** Blacktide streams live ship positions through Kafka, cleans
and stores them, detects suspicious behaviour with explainable rules and machine-learning models, and answers
analysts' questions with a team of agents whose every claim is re-checked against the database before it is shown.

![Python](https://img.shields.io/badge/python-3.12-3776AB) ![Kafka](https://img.shields.io/badge/Apache_Kafka-event_streaming-231F20)
![Spark](https://img.shields.io/badge/Spark-Structured_Streaming-E25A1C) ![TimescaleDB](https://img.shields.io/badge/TimescaleDB-PostGIS-FDB515)
![FastAPI](https://img.shields.io/badge/FastAPI-REST_%2B_WebSocket-009688) ![React](https://img.shields.io/badge/React-TypeScript-61DAFB)
![Ollama](https://img.shields.io/badge/Ollama-local_LLM-000000)

---

## Contents

- [What it does](#what-it-does)
- [Architecture](#architecture)
- [The agent system](#the-agent-system)
- [Quick start](#quick-start)
- [Configuration](#configuration)
- [Project structure](#project-structure)
- [Testing](#testing)
- [Documentation](#documentation)
- [Limitations](#limitations)
- [Data sources and credits](#data-sources-and-credits)

## What it does

| Area | Features |
|---|---|
| **Live picture** | Thousands of vessels on a live map over WebSocket, server-side clustering when zoomed out, class filters, track and 60-minute forecast per ship |
| **Detection** | 14 explainable rule detectors (position jumps, AIS gaps, collision risk, meetings at sea, loitering, impossible speeds, identity changes, …) plus an Isolation Forest behaviour model, fused into one risk score |
| **Findings on the map** | Every map draws a ship's findings where they happened, with a colour legend: dotted lines for position jumps and silent gaps, a line to the other ship for collision risks and meetings. Stretches with no reports for more than 10 minutes are drawn dashed ("path unknown") |
| **Explained findings** | One click explains a finding in plain English: the evidence is rewritten as numbered facts, and the local LLM explains them with citations. Numbers it did not read in a fact are rejected |
| **Investigations** | Ask a question in plain English ("Did ATLANTIC meet another ship?", "How busy is the North Sea?"). Agents plan, gather evidence, draft claims, re-run every query to verify them, and write a report, a direct answer and a PDF |
| **Agents tab** | The agent workflow drawn live: the orchestrator, the sub-agents with their model, memory and tools, and the RAG pipeline. Working agents and the tool being called light up while a run is in progress |
| **Forecasting and lanes** | Kalman, LSTM and Transformer trajectory models (each promoted only if it beats its baseline) and shipping lanes learned from traffic |
| **Operations** | JWT login with roles, signed agent messages, a hash-chained audit log, light and dark themes |

## Architecture

```text
                    ┌──────────────┐
  Open Waters WSS ─►│   producer   │─► Kafka  ais.raw ──────────────┐
                    └──────────────┘                                ▼
                                                            ┌──────────────┐
                                     ais.invalid / ais.dlq ◄│    writer    │─► TimescaleDB + PostGIS
                                                            └──────┬───────┘        ▲        │
                                                                   ▼                │        │
                                                          Kafka  ais.clean          │        │
                                                            │            │          │        │
                                                            ▼            ▼          │        ▼
                                                   Spark Structured   API WebSocket │   FastAPI /api/v1
                                                   Streaming (5-min)  live feed     │        │
                                                            │                       │        ▼
                                                            ▼                       │   React dashboard
                                                     Kafka ais.metrics              │
                                                                                    │
                       analytics worker (detectors) · ML worker (models) · enrich ──┘
                       agent system (investigations) ◄──► local LLM (Ollama, qwen2.5:3b)
```

### Kafka topics

| Topic | Partitions | Retention | Purpose |
|---|---|---|---|
| `ais.raw` | 6 | 3 days | Untouched feed frames, kept for replay |
| `ais.clean` | 6 | 1 day | Validated positions, keyed by MMSI so each ship's reports stay in order |
| `ais.invalid` | 3 | 7 days | Reports that failed validation, with the reason |
| `ais.dlq` | 3 | 14 days | Frames that crashed processing (dead-letter queue) |
| `ais.metrics` | 3 | 7 days | Spark's rolling 5-minute fleet metrics |

Topics are created by code with explicit partitions and retention; automatic topic creation is disabled. See
[docs/kafka_info.md](docs/kafka_info.md).

### Services

| Service | Role |
|---|---|
| `producer` | Subscribes to the Open Waters AIS WebSocket and publishes raw frames to `ais.raw` |
| `writer` | Decodes and validates, writes positions to TimescaleDB, publishes `ais.clean` / `ais.invalid` / `ais.dlq` |
| `spark` | Structured Streaming over `ais.clean`: per-region 5-minute windows into `ais.metrics` |
| `analytics-worker` | Runs the detectors and baselines, stores findings with their full evidence |
| `ml-worker` | Scores behaviour, risk and forecasts with the promoted models |
| `enrich` | Vessel identity, ports and photos |
| `api` | FastAPI REST + WebSocket, authentication and the agent system |
| `postgres` | TimescaleDB with PostGIS (positions, findings, investigations, audit log) |
| `migrate` | Alembic migrations and retention policy, run on every start |

## The agent system

Investigations are run by agents that talk only through signed messages routed by an orchestrator.

```text
 Analyst question ─┐                      ┌─► Fleet sub-agent ──────────┐
                   ├─► Orchestrator ──────┼─► Data quality sub-agent ───┤   each: ReAct loop, typed tools,
 Anomaly trigger ──┘   + Planner (LLM)    ├─► Analytics sub-agent ──────┤   local LLM reasoner, tool quota
                       writes a task DAG  └─► Route intelligence ───────┘
                                                                        ▼
            RAG pipeline:  Retrieve ─► Evidence ─► Draft claims ─► Explain ─► Verify ─► Report ─► Answer
                           (SQL tools)  (typed)   (Investigation) (Explain-  (Validator  (Reporting) (local LLM,
                                                                   ability)   re-runs     grounded)
                                                        ▲                     every query)
                                                        └──── failed claims: correction loop (≤ 2 rounds) ┘
```

- **Planning.** The planner (local LLM, with a rule-based fallback) turns the question into a task graph and
  activates only the sub-agents it needs. Questions the AIS data cannot answer (ownership, cargo, crew) are
  declined instead of guessed.
- **Tool use.** Each sub-agent runs a ReAct loop: it reasons, picks one typed tool at a time (traffic counts,
  trajectory summary, gaps, port calls, nearby vessels, …) and stops within its quota. Every tool result becomes a
  typed evidence item tied to the query that produced it.
- **Retrieval-augmented generation.** Retrieval is structured: SQL tools over the AIS database rather than a
  vector store. The answer agent writes only from facts the validator has verified; every sentence must cite a fact
  and every number must come from the facts it cites, or the answer is withheld.
- **Verification.** The validator re-runs each claim's query independently. Failed claims go back to the
  investigation agent for correction; if they still fail, the report is blocked.
- **Autonomy.** Always-on data agents raise signed triggers on severe findings, and the orchestrator opens an
  automatic brief within rate limits.
- **Zero trust.** Per-agent signing keys, an allow-list of who may message whom, replay protection and a
  hash-chained audit log.

Details: [docs/INVESTIGATIONS.md](docs/INVESTIGATIONS.md).

## Quick start

**Requirements:** Docker Desktop, Node.js 20+, a free [Open Waters AIS](https://openwaters.io/ais/) token, and optionally
[Ollama](https://ollama.com) for the language-model features.

1. **Configure.** Copy the template and fill in every required value. Generate secrets with
   `python -c "import secrets; print(secrets.token_urlsafe(48))"`.

   ```bash
   cp .env.example .env
   ```

2. **Start the local LLM** (optional, recommended). Without it, investigations still run on rule-based planning
   and the verified reports are unchanged; only the written answers and explanations are unavailable.

   ```bash
   ollama pull qwen2.5:3b
   ```

3. **Start the stack.** Migrations run automatically.

   ```bash
   docker compose up -d --build
   ```

4. **Create a login.**

   ```bash
   docker compose exec -e DEV_PW=choose-a-password api python -m services.api.v1.auth create-user analyst --role analyst --password-env DEV_PW
   ```

5. **Load place names** (once), so questions such as "traffic near Shingu, Wakayama" can be answered for a
   circle around a town. Download `cities1000.zip`, `countryInfo.txt` and `admin1CodesASCII.txt` from
   [GeoNames](https://download.geonames.org/export/dump/) into `data/reference/geonames`, unzip the first,
   then:

   ```bash
   DATABASE_URL=postgresql://ship:<password>@127.0.0.1:5433/ship python -m enrich.seed_places
   ```

6. **Start the dashboard** and open http://localhost:5173.

   ```bash
   npm --prefix frontend install
   npm --prefix frontend run dev
   ```

| Endpoint | Address |
|---|---|
| Dashboard | http://localhost:5173 |
| REST API and OpenAPI docs | http://localhost:8000/api/v1 · http://localhost:8000/docs |
| PostgreSQL | `127.0.0.1:5433` |
| Kafka (host access) | `127.0.0.1:29092` |

All ports are bound to localhost only. Starting, stopping and troubleshooting: [docs/RUN_LOCAL.md](docs/RUN_LOCAL.md).

## Configuration

Settings come from `.env` (never committed). The most important:

| Variable | Default | Meaning |
|---|---|---|
| `SHIP_OPENWATERS_TOKEN` | required for live data | Open Waters AIS token; used server-side only |
| `POSTGRES_PASSWORD`, `SHIP_JWT_SECRET`, `AGENT_SIGNING_SECRET` | required | Database password, login token secret, agent message signing secret |
| `SHIP_LLM_PROVIDER` / `SHIP_LLM_MODEL` / `SHIP_LLM_BASE_URL` | `ollama` / `qwen2.5:3b` / `http://host.docker.internal:11434` | Local language model |
| `AGENT_PLANNER`, `AGENT_REASONER` | `llm` | `llm` or `rules`: who writes the task plan and picks each sub-agent's next tool |
| `AGENT_TRIGGERS` | `true` | Open automatic briefs from data-agent triggers |
| `POSITION_RETENTION_DAYS` | `90` | Days of raw positions kept |
| `REALTIME_SOURCE` | `kafka` | Live feed source: `kafka` (`ais.clean`) or `db` (polling) |

The full list, including Kafka security settings, is in [.env.example](.env.example).

## Project structure

```text
ingest/            AIS decoding, validation, Kafka producer and writer
src/ship_analytics Shared Kafka clients, settings and LLM provider
analytics/         Detectors, baselines, trajectory analytics, forecasting baseline
models/            Model training, evaluation, registry and serving (Isolation Forest, Kalman, LSTM, Transformer, lanes)
investigation/     Agent system: orchestrator, planner, ReAct tools, validator, reporting, answer and finding explanations
services/api/      FastAPI application (REST, WebSocket, auth)
enrich/            Vessel identity, ports and photos
db/alembic/        Database migrations
frontend/          React + TypeScript dashboard (Vite, Tailwind, MapLibre)
contracts/         OpenAPI schema and generated TypeScript types
scripts/           Data download (DMA), contract export, load tests
tests/             Unit, integration and API tests
docs/              Architecture, Kafka, API, analytics, ML and investigation guides
```

## Testing

```bash
uv sync --extra dev --extra processing
python -m pytest tests --ignore=tests/spark_tests
```

- Database tests need `INGEST_TEST_DATABASE_URL` pointing at a throwaway database; they are skipped without it.
- Spark tests need Java and run inside the Spark image (see `.github/workflows/ci.yml`).
- Lint with `ruff check .` and typecheck the dashboard with `npx tsc --noEmit -p frontend`.
- After changing API models, regenerate the contracts with `python -m scripts.export_contracts`; a test fails if
  they are stale.

## Documentation

| Document | Contents |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Services, data flow and design decisions |
| [docs/kafka_info.md](docs/kafka_info.md) | Kafka topics, partitions, configuration and code |
| [docs/RUN_LOCAL.md](docs/RUN_LOCAL.md) | Starting, stopping, checking and troubleshooting |
| [docs/INGESTION.md](docs/INGESTION.md) | AIS decoding and validation |
| [docs/ANALYTICS.md](docs/ANALYTICS.md) | Detectors and baselines |
| [docs/ML.md](docs/ML.md) | Models, evaluation and promotion gates |
| [docs/INVESTIGATIONS.md](docs/INVESTIGATIONS.md) | The agent system and grounded answers |
| [docs/API.md](docs/API.md) | REST and WebSocket API |
| [docs/DATASETS.md](docs/DATASETS.md) | Training data to download |

## Limitations

- **Coverage.** The free Open Waters tier covers 400 square degrees, so each region subscribes only to its busiest
  waters (`subscribe` in `config/regions.yaml`). The feed has gaps; small craft may report only every few minutes. A track line
  joins reports with straight segments, so it can cross land between sparse reports (shown dashed above 10 minutes).
- **Forecasts.** When the last 30 minutes of track have gaps, the forecast falls back to dead reckoning, which
  assumes the last speed, course and turn rate continue.
- **Models.** The ML models are trained on Danish Maritime Authority data and applied worldwide; accuracy is best
  in similar waters.
- **Language model.** The local 3B model can word things loosely. It cannot add facts or numbers: anything that
  fails the grounding check is withheld, and the underlying facts are always shown.
- **AIS scope.** AIS says where a ship is and what it declares, not who owns it or what it carries; such questions
  are declined.

## Data sources and credits

- Live AIS: [Open Waters AIS](https://openwaters.io/ais/), with data from the Norwegian Coastal Administration
  (NLOD), BarentsWatch, Digitraffic / Fintraffic (CC BY 4.0), AISHub and volunteer receivers. Before 31 December
  2026: [aisstream.io](https://aisstream.io)
- Historical AIS for training: [Danish Maritime Authority](http://aisdata.ais.dk/)
- Basemaps: © [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors, © [CARTO](https://carto.com/)
- Place names: [GeoNames](https://www.geonames.org/) (CC BY 4.0)
- Local language model: [Qwen2.5](https://github.com/QwenLM/Qwen2.5) via [Ollama](https://ollama.com)
