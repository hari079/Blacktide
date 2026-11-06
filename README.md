# Blacktide

Real-time maritime intelligence on open AIS data: live vessel tracking, explainable anomaly detection, trajectory forecasting, learned shipping lanes and grounded investigations.

```text
AISStream ─► producer ─► Kafka ais.raw ─► writer ─► TimescaleDB ◄─ analytics worker, ML models
                                             │            │
                                             ▼            ▼
                                       Kafka ais.clean   API (REST)
                                         │       │        │
                                         ▼       ▼        ▼
                              API WebSocket    Spark    React dashboard
                                 feed      5-min windows
```

- **Kafka** carries every live message. Raw frames are kept for replay.
- **TimescaleDB + PostGIS** stores positions, findings and reports.
- **Spark Structured Streaming** computes rolling 5-minute fleet metrics.
- **Analytics worker** runs 15 explainable detectors and the ML models.
- **FastAPI** serves `/api/v1` and the `aquatrace.stream.v1` WebSocket.
- **React** dashboard in `frontend/`.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the design.

## Quick start

You need Docker Desktop, plus Node.js for the dashboard.

1. Create your settings, then fill in every required value:

   ```bash
   cp .env.example .env
   ```

2. Start the stack:

   ```bash
   docker compose up -d --build
   ```

3. Create a login:

   ```bash
   docker compose exec -e DEV_PW=choose-a-password api python -m services.api.v1.auth create-user analyst --role analyst --password-env DEV_PW
   ```

4. Start the dashboard, then open http://localhost:5173:

   ```bash
   npm --prefix frontend install
   ```

   ```bash
   npm --prefix frontend run dev
   ```

Full commands are in [docs/RUN_LOCAL.md](docs/RUN_LOCAL.md).

## Documentation

| Document | Contents |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Services, data flow and design decisions |
| [docs/RUN_LOCAL.md](docs/RUN_LOCAL.md) | Starting, stopping, checking and troubleshooting |
| [docs/kafka_info.md](docs/kafka_info.md) | Kafka topics, partitions, configuration and code |
| [docs/DATASETS.md](docs/DATASETS.md) | Training data to download |
| [docs/API.md](docs/API.md) | REST and WebSocket API |
| [docs/ANALYTICS.md](docs/ANALYTICS.md) | Detectors and baselines |
| [docs/ML.md](docs/ML.md) | Models and evaluation |
| [docs/INVESTIGATIONS.md](docs/INVESTIGATIONS.md) | Grounded investigation agents |
| [docs/INGESTION.md](docs/INGESTION.md) | AIS decoding and validation |

## Development

Install the project and its test tools:

```bash
uv sync --extra dev --extra processing
```

Run the tests. Database tests need `INGEST_TEST_DATABASE_URL` pointing at a throwaway database:

```bash
python -m pytest tests --ignore=tests/spark_tests
```

Spark tests need Java, so they run inside the Spark image (see `.github/workflows/ci.yml`).

## Data sources

- [AISStream](https://aisstream.io) live feed
- [Danish Maritime Authority](http://aisdata.ais.dk/) historical AIS
- Map data © OpenStreetMap contributors, © CARTO
