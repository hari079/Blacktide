# Running Blacktide

Everything except the dashboard runs in Docker. Run these commands from the project folder.

## Start

Open Docker Desktop first and wait until it is running.

Start the stack:

```bash
docker compose up -d
```

Check that every service is up. `migrate` should show `Exited (0)`; that is normal.

```bash
docker compose ps -a
```

Start the dashboard in a separate terminal, then open http://localhost:5173:

```bash
npm --prefix frontend run dev
```

Your login is in `frontend/dev-login.local`.

## Stop

Stop every service. Your data stays in Docker volumes.

```bash
docker compose stop
```

Services have a restart policy, so they come back with Docker Desktop until you stop them.

## After changing code

Rebuild and restart everything that changed:

```bash
docker compose up -d --build
```

## Check that it is working

Latency from the AIS feed socket to the API:

```bash
curl http://127.0.0.1:8000/api/v1/health/latency
```

Vessels updated in the last minute, per the database:

```bash
docker compose exec postgres psql -U ship -d ship -c "select count(*) from vessel_latest where updated_at > now()-interval '1 minute'"
```

Writer lag on Kafka. `LAG` should stay near 0:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group ais-writer
```

Messages by region and rows written:

```bash
docker compose exec postgres psql -U ship -d ship -c "select instance, snapshot->'messages_by_region', snapshot->'rows_written' from ingestion_status"
```

Follow a service's logs (`producer`, `writer`, `api`, `spark`, `analytics-worker`, `kafka`):

```bash
docker compose logs -f writer
```

End-to-end WebSocket latency and load test. The token is `SHIP_API_TOKEN` in `.env`:

```bash
python -m scripts.ws_load --clients 50 --seconds 60 --token YOUR_TOKEN
```

## Replay the last 3 days

Stop the writer, move its offsets back to the start, then start it again. Stored rows are not duplicated.

```bash
docker compose stop writer
```

```bash
docker compose exec kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 --group ais-writer --topic ais.raw --reset-offsets --to-earliest --execute
```

```bash
docker compose start writer
```

## Language model (direct answers)

The Investigations page writes a direct answer with a local model through Ollama. Install it once on the
host (Windows: `winget install Ollama.Ollama`, macOS: the app from ollama.com, Linux: the install script),
then pull the model:

```bash
ollama pull qwen2.5:3b
```

It needs about 2 GB of disk and runs on the GPU when one is available (an RTX 3050 with 4 GB holds it
fully). The API container reaches it at `http://host.docker.internal:11434` (`SHIP_LLM_BASE_URL`). Without
Ollama, investigations still work and the answer box shows the verified template answer.

## Users

Create a user or reset a password. Roles are `viewer`, `analyst` and `admin`.

```bash
docker compose exec -e DEV_PW=choose-a-password api python -m services.api.v1.auth create-user analyst --role analyst --password-env DEV_PW
```

## Data retention

Raw positions are compressed after 7 days and dropped after `POSITION_RETENTION_DAYS` (default 90) in `.env`. Set it to 0 to keep everything, or to 8 or more. The `migrate` service re-applies the setting on every start, so after changing it run:

```bash
docker compose up -d migrate
```

The hourly and per-minute traffic-density aggregates are not dropped, so long-term traffic history survives. Rejected messages are kept for 30 days.

## Backups

Git holds the code, but not the database, the trained models (`artifacts/`) or the reference data (`data/reference/`). Back them up with the stack running:

```bash
uv run python -m scripts.backup --dest D:/blacktide-backups
```

Each run writes a timestamped folder with `ship.dump` (a consistent `pg_dump` of the live database), `artifacts.zip`, `reference.zip` and a `manifest.json` of SHA-256 checksums, and keeps the newest 5 (`--keep`). Without `--dest` it writes to `backups/` in the project, which protects against mistakes but not against losing the disk. `--with-training-data` also adds `data/processed/`, which can instead be downloaded again.

TimescaleDB needs its pre- and post-restore steps around `pg_restore`. Restore into a new database first, check it, then point the stack at it or rename it. These commands were tested against a real backup:

```bash
docker compose exec -T postgres psql -U ship -d postgres -c "CREATE DATABASE ship_restored"
```

```bash
docker compose exec -T postgres psql -U ship -d ship_restored -c "CREATE EXTENSION IF NOT EXISTS timescaledb" -c "SELECT timescaledb_pre_restore()"
```

```bash
docker compose exec -T postgres pg_restore -U ship -d ship_restored --no-owner < backups/<timestamp>/ship.dump
```

```bash
docker compose exec -T postgres psql -U ship -d ship_restored -c "SELECT timescaledb_post_restore()"
```

Unzip `artifacts.zip` and `reference.zip` in the project folder to restore the models and reference data.

## Tests

Run these with the project's virtual environment active. `ship_test` is a throwaway database, so use your own password in the URL.

```bash
INGEST_TEST_DATABASE_URL=postgresql://ship:YOUR_PASSWORD@127.0.0.1:5433/ship_test python -m pytest tests --ignore=tests/spark_tests
```

Spark tests run in the Spark image, because they need Java. In Git Bash, put `MSYS_NO_PATHCONV=1` in front of this command.

```bash
docker run --rm -v "$PWD/tests:/opt/ship/tests:ro" -u root aquatrace-spark:latest sh -c "pip install --quiet pytest && python -m pytest tests/spark_tests -q -p no:cacheprovider"
```

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| Dashboard is blank | Dev server lost its API proxy after files changed | Restart `npm --prefix frontend run dev` |
| `POSTGRES_PASSWORD` error on start | `.env` is incomplete | Compare it with `.env.example` |
| No live vessels | `producer` is down or the Open Waters token is missing or invalid | `docker compose logs producer` |
| Consumer `LAG` keeps growing | `writer` is down or the database is slow | `docker compose logs writer` |
| Kafka commands fail in Git Bash | Git Bash rewrites `/opt/...` paths | Use PowerShell, or set `MSYS_NO_PATHCONV=1` |
