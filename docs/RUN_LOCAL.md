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

Latency from the AISStream socket to the API:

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

## Users

Create a user or reset a password. Roles are `viewer`, `analyst` and `admin`.

```bash
docker compose exec -e DEV_PW=choose-a-password api python -m services.api.v1.auth create-user analyst --role analyst --password-env DEV_PW
```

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
| No live vessels | `producer` is down or the AISStream key is invalid | `docker compose logs producer` |
| Consumer `LAG` keeps growing | `writer` is down or the database is slow | `docker compose logs writer` |
| Kafka commands fail in Git Bash | Git Bash rewrites `/opt/...` paths | Use PowerShell, or set `MSYS_NO_PATHCONV=1` |
