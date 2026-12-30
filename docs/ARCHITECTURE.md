# Architecture

## Data flow

```text
                     ┌───────────────┐
 OpenWaters  WSS ──► │   producer    │  python -m ingest producer
                     └───────┬───────┘
                             │ raw frames, key = MMSI, header = received_at
                             ▼
                     ┌───────────────┐
                     │ Kafka ais.raw │  6 partitions, kept 3 days for replay
                     └───────┬───────┘
                             ▼
                     ┌───────────────┐      ais.invalid (rejected reports)
                     │    writer     │ ───► ais.dlq     (frames that crashed processing)
                     │ group         │
                     │ ais-writer    │ ───► TimescaleDB (stored first)
                     └───────┬───────┘
                             │ then published
                             ▼
                     ┌───────────────┐
                     │Kafka ais.clean│  6 partitions
                     └───┬───────┬───┘
                         │       │
             ┌───────────┘       └───────────┐
             ▼                               ▼
     ┌───────────────┐              ┌────────────────┐
     │ API feed      │              │ Spark job      │
     │ per-process   │              │ 5-minute       │
     │ group         │              │ sliding windows│
     └───────┬───────┘              └───┬────────┬───┘
             ▼                          ▼        ▼
     WebSocket clients          window_metric  ais.metrics
```

The analytics worker reads TimescaleDB on a schedule and writes findings and risk scores back to it. The API serves those through REST and pushes new findings over the WebSocket.

## Services

| Service | Command | Purpose | State |
|---|---|---|---|
| `producer` | `python -m ingest producer` | Open Waters AIS to `ais.raw` | None |
| `writer` | `python -m ingest writer` | Validate, store, publish `ais.clean` | Kafka offsets |
| `api` | `uvicorn services.api.main:app` | REST, WebSocket, auth | None |
| `analytics-worker` | `python -m analytics.worker --jobs …` | Detectors, baselines, collision and rendezvous checks | TimescaleDB |
| `ml-worker` | `python -m analytics.worker --jobs ml` | ML risk scoring on its own CPU core | TimescaleDB |
| `enrich` | `python -m enrich` | Vessel photos and ports | Photo cache |
| `spark` | `spark-submit …/job.py` | Sliding-window metrics | Checkpoint volume |
| `kafka` | `apache/kafka:4.2.0` | Message log (KRaft, no ZooKeeper) | `kafka-data` |
| `postgres` | TimescaleDB + PostGIS | Primary store | `timescale-data` |

## Design decisions

### Why raw frames go to Kafka untouched

`ais.raw` holds exactly what the feed sent. If a validation rule changes or a bug is found, resetting the `ais-writer` group replays the last three days.

### Why writes come before publishing

The writer stores a batch, then publishes it, then commits offsets. Anything a client sees on the WebSocket is therefore already in the database, so a snapshot and the live stream agree.

### Delivery guarantee

Delivery is at-least-once. A crash can replay the last poll, and the `vessel_positions_dedup` unique constraint makes that replay harmless. The producer uses Kafka idempotence, so its retries cannot duplicate or reorder messages within a partition.

### Why the API consumes Kafka directly

Reading `ais.clean` removes the database polling step, which was the largest source of delay. Each API process uses its own consumer group, so every process sees every update. It never commits offsets, because a client that reconnects gets a fresh snapshot from the database. Setting `REALTIME_SOURCE=db` switches back to polling, for running without a broker.

### Why Spark computes metrics, not the live path

Spark's micro-batches add seconds of delay, which is wrong for live positions but right for rolling aggregates over 5 minutes. The hot path stays lean, and Spark does the stateful windowing it is good at.

### Partitioning

The key is the MMSI, so each vessel's reports stay in order. That ordering matters because the writer's GPS-jump check compares consecutive positions. Six partitions allow up to six writers.

## Scaling out

| Need | Change |
|---|---|
| More write throughput | Run more `writer` containers; Kafka shares the partitions |
| Broker redundancy | Add brokers and set `SHIP_KAFKA_REPLICATION_FACTOR=3` |
| More API capacity | Run more `api` containers behind a load balancer |
| More regions | Edit `config/regions.yaml` and restart `producer` and `writer` |

## Security

- Secrets come from `.env` only, with no defaults in Compose or code.
- Every published port binds to `127.0.0.1`.
- Containers run as non-root users.
- The Open Waters token stays in the `producer` service and is never logged.
- Kafka uses `PLAINTEXT` on Docker's private network. Set `SHIP_KAFKA_SECURITY_PROTOCOL=SASL_SSL` if brokers sit on a real network.
