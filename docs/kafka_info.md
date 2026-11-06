# Kafka in Blacktide

This document answers the Kafka questions about the project, with the exact code behind each answer. Every code block is copied directly from the repository and names its file and line numbers.

**Kafka now carries all live data.** Every AIS message passes through it, from the producer to the database, the WebSocket and Spark.

## Quick answers

| # | Question | Short answer |
|---|---|---|
| 1 | Producer and consumer | `ingest.producer` writes `ais.raw`. `ingest.consumer`, the API feed and Spark consume. |
| 2 | Partitions and storage | 6 partitions on `ais.raw` and `ais.clean`, 3 on the others. Replication factor 1. Stored in the `kafka-data` volume. |
| 3 | Topics | 5 topics, linked by the writer and Spark. The MMSI key ties a vessel's records together. |
| 4 | Clusters and metadata | One-node KRaft cluster, no ZooKeeper. Inspected with Kafka's CLI tools. |
| 5 | Configuration | `docker-compose.yml` for the broker, `src/ship_analytics/kafka.py` for topics and clients. |
| 6 | Dockerized Kafka | The `kafka:` service, image `apache/kafka:4.2.0`. |
| 7 | Elasticsearch | **Not used.** Queries are SQL/PostGIS on TimescaleDB. |
| 8 | Logs and visualization | `docker compose logs`, `/metrics` and `/api/v1/health/latency`. Data is shown in the React dashboard. There is no Kafka UI, Prometheus server or Grafana. |
| 9 | How it works | See [Question 9](#9-how-kafka-is-implemented-and-how-it-works). |

```text
AISStream → producer → ais.raw → writer → TimescaleDB
                                   ├→ ais.clean → API WebSocket feed
                                   │           → Spark → window_metric, ais.metrics
                                   ├→ ais.invalid
                                   └→ ais.dlq
```

---

## 1. Producer and Consumer

| Role | Code | Group | Reads | Writes |
|---|---|---|---|---|
| Producer | `ingest/producer.py` | None | AISStream | `ais.raw` |
| Consumer and producer | `ingest/consumer.py` | `ais-writer` | `ais.raw` | `ais.clean`, `ais.invalid`, `ais.dlq` |
| Consumer | `services/realtime/kafka_feed.py` | `api-realtime-<host>-<pid>` | `ais.clean` | Nothing |
| Consumer and producer | `services/stream_processor/job.py` | Managed by Spark | `ais.clean` | `ais.metrics` |

### The producer

**File:** [`ingest/producer.py`](../ingest/producer.py#L63), lines 63–76

```python
async def publish(self, received_at: datetime, frame: str | bytes) -> None:
    key, msg_type = frame_key(frame)
    self.metrics.on_message(msg_type or "unknown")
    value = frame.encode() if isinstance(frame, str) else frame
    headers = [(HEADER_RECEIVED_AT, received_at.isoformat().encode())]
    while True:
        try:
            self.producer.produce(self.topic, key=key, value=value, headers=headers,
                                  on_delivery=self._delivered)
            break
        except BufferError:  # local queue full: serve deliveries, then retry
            self.producer.poll(0.05)
            await asyncio.sleep(0)
    self.producer.poll(0)
```

| Line | Meaning |
|---|---|
| `frame_key(frame)` | Finds the ship's MMSI to use as the message key. |
| `headers` | Stores the arrival time, used later to measure latency. |
| `produce(...)` | Queues the untouched frame for `ais.raw`. |
| `on_delivery` | Called when the broker confirms or refuses the message. |
| `except BufferError` | If the local queue is full, it waits instead of dropping data. |
| `poll(0)` | Serves delivery reports without blocking. |

The MMSI key is the important part: all messages from one ship go to the same partition and stay in order.

### The writer

**File:** [`ingest/consumer.py`](../ingest/consumer.py#L102), lines 102–119

```python
async def process(self, messages: list[Message]) -> None:
    for message in messages:
        error = message.error()
        if error is not None:
            if error.code() != KafkaError._PARTITION_EOF:
                self.metrics.last_error = str(error)[:200]
                logger.warning("kafka consumer error: %s", error)
            continue
        self.metrics.on_receive()
        try:
            await self.processor.handle(received_at_of(message), message.value())
        except Exception as exc:  # poison message: park it and keep the stream moving
            logger.exception("frame failed; sending to %s", TOPIC_DLQ)
            self.metrics.on_reject("processing_error")
            self._dead_letter(message, exc)
    await self.writer.flush()
    self.publish()
    self.consumer.commit(asynchronous=True)
```

| Step | Meaning |
|---|---|
| `processor.handle(...)` | Decodes and validates one frame. |
| `except Exception` | A frame that crashes processing goes to `ais.dlq`, and the stream continues. |
| `writer.flush()` | Stores the batch in TimescaleDB first. |
| `self.publish()` | Then publishes to `ais.clean` and `ais.invalid`. |
| `consumer.commit(...)` | Marks the batch done, last of all. |

That order gives **at-least-once** delivery. A crash can replay a batch, and a unique constraint on `vessel_positions` makes the replay harmless.

### The API consumer

**File:** [`services/realtime/kafka_feed.py`](../services/realtime/kafka_feed.py#L117), lines 117–139

```python
async def run(self, stop: asyncio.Event) -> None:
    group = f"api-realtime-{socket.gethostname()}-{os.getpid()}"
    consumer = Consumer(self.kafka.consumer_config("api-realtime", group, offset_reset="latest"))
    consumer.subscribe([TOPIC_CLEAN])
    next_names = 0.0
    logger.info("streaming %s group=%s", TOPIC_CLEAN, group)
    try:
        while not stop.is_set():
            if time.monotonic() >= next_names:
                await self._refresh_names()
                next_names = time.monotonic() + self.names_every_s
            messages = await asyncio.to_thread(consumer.consume, 1000, 0.02)
            values = []
            for message in messages:
                error = message.error()
                if error is None:
                    values.append(message.value())
                elif error.code() != KafkaError._PARTITION_EOF:
                    logger.warning("kafka consumer error: %s", error)
            if values:
                await self.handle(values)
    finally:
        await asyncio.to_thread(consumer.close)
```

Each API process has its own group, so every process sees every update. It starts from `latest` and never commits, because a browser only needs what is happening now.

### The Spark consumer

**File:** [`services/stream_processor/job.py`](../services/stream_processor/job.py#L115), lines 115–119

```python
raw = (spark.readStream.format("kafka").options(**options)
       .option("subscribe", TOPIC_CLEAN)
       .option("startingOffsets", "latest")
       .option("failOnDataLoss", "false")
       .load())
```

Spark tracks its own position in the checkpoint folder, not in Kafka's consumer offsets.

---

## 2. How many partitions, and where are you storing

**File:** [`src/ship_analytics/kafka.py`](../src/ship_analytics/kafka.py#L47), lines 47–48

```python
TOPICS = (
    TopicSpec(TOPIC_RAW, 6, 3 * _DAY_MS, 2 * _GIB),
```

Each line sets the topic name, partitions, retention time and maximum size per partition. Replication factor is 1, because there is one broker.

**Why 6 partitions?** Up to 6 writers can share the work. Order is guaranteed only within a partition, which is why the MMSI key matters.

Topics are created by this code, which every service runs at startup. It is safe to run repeatedly:

**File:** [`src/ship_analytics/kafka.py`](../src/ship_analytics/kafka.py#L130), lines 130–150

```python
def ensure_topics(settings: KafkaSettings | None = None, *, timeout_s: float = 30.0) -> None:
    """Create missing topics and apply retention. Safe to call from every service."""
    settings = settings or get_kafka_settings()
    client = AdminClient(settings.client_config("topic-admin"))
    futures = client.create_topics(
        [NewTopic(t.name, num_partitions=t.partitions, replication_factor=settings.replication_factor,
                  config=t.config) for t in TOPICS],
        request_timeout=timeout_s,
    )
    for name, future in futures.items():
        try:
            future.result(timeout_s)
        except Exception as exc:
            if "TOPIC_ALREADY_EXISTS" not in str(exc):
                raise RuntimeError(f"could not create topic {name}") from exc
    resources = [ConfigResource(ConfigResource.Type.TOPIC, t.name, set_config=t.config) for t in TOPICS]
    for resource, future in client.alter_configs(resources).items():
        try:
            future.result(timeout_s)
        except Exception as exc:
            raise RuntimeError(f"could not configure topic {resource.name}") from exc
```

Automatic topic creation is turned off in Compose, so a typo cannot create a stray topic.

### Where the data is stored

**File:** [`docker-compose.yml`](../docker-compose.yml#L67), lines 67–69

```yaml
  KAFKA_LOG_DIRS: /var/lib/kafka/data
volumes:
  - kafka-data:/var/lib/kafka/data
```

Each partition is a folder such as `ais.raw-0`, holding `.log` files with the messages plus `.index` and `.timeindex` files.

---

## 3. How many topics, how are they linked, and local storage

| Topic | Partitions | Kept for | Purpose |
|---|---|---|---|
| `ais.raw` | 6 | 3 days | Untouched AISStream frames, for replay |
| `ais.clean` | 6 | 1 day | Validated positions |
| `ais.invalid` | 3 | 7 days | Reports that failed validation |
| `ais.dlq` | 3 | 14 days | Frames that crashed processing |
| `ais.metrics` | 3 | 7 days | Spark's window results |

Kafka does not link topics; application code does. The writer reads `ais.raw` and writes the next topics, and Spark reads `ais.clean` and writes `ais.metrics`. The MMSI key is the same on `ais.raw` and `ais.clean`.

| Stored data | Location | Docker volume |
|---|---|---|
| Kafka messages and metadata | `/var/lib/kafka/data` | `kafka-data` |
| Consumer offsets | Internal topic `__consumer_offsets` | `kafka-data` |
| Spark's position | `/opt/ship/checkpoints` | `spark-checkpoints-v3` |
| Positions, findings, metrics | TimescaleDB | `timescale-data` |

---

## 4. How are you looking at clusters and metadata

The cluster is **one KRaft node**. One process is both broker and controller, so there is no ZooKeeper.

**File:** [`docker-compose.yml`](../docker-compose.yml#L54), lines 54–55

```yaml
KAFKA_NODE_ID: 1
KAFKA_PROCESS_ROLES: broker,controller
```

Run these from the project folder while Kafka is running. In Git Bash, set `MSYS_NO_PATHCONV=1` first.

List topics:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list
```

Show partitions, leaders and replicas:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic ais.raw
```

Show the cluster status:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-metadata-quorum.sh --bootstrap-server localhost:9092 describe --status
```

List consumer groups:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 --list
```

Show the writer's position and lag:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group ais-writer
```

Read 5 raw messages with their keys:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh --bootstrap-server localhost:9092 --topic ais.raw --from-beginning --max-messages 5 --property print.key=true
```

Output captured from this system:

```text
Topic: ais.raw  PartitionCount: 6  ReplicationFactor: 1  
  Topic: ais.raw  Partition: 0  Leader: 1  Replicas: 1  Isr: 1  Elr:   LastKnownElr: 
  Topic: ais.raw  Partition: 1  Leader: 1  Replicas: 1  Isr: 1  Elr:   LastKnownElr: 
  Topic: ais.raw  Partition: 2  Leader: 1  Replicas: 1  Isr: 1  Elr:   LastKnownElr: 
  Topic: ais.raw  Partition: 3  Leader: 1  Replicas: 1  Isr: 1  Elr:   LastKnownElr: 
  Topic: ais.raw  Partition: 4  Leader: 1  Replicas: 1  Isr: 1  Elr:   LastKnownElr: 
  Topic: ais.raw  Partition: 5  Leader: 1  Replicas: 1  Isr: 1  Elr:   LastKnownElr:
```

```text
GROUP          TOPIC     PARTITION CURRENT-OFFSET LOG-END-OFFSET LAG
ais-writer     ais.raw   0         14359          14364          5
ais-writer     ais.raw   1         13488          13493          5
ais-writer     ais.raw   2         13282          13288          6
ais-writer     ais.raw   3         14111          14121          10
ais-writer     ais.raw   4         13109          13117          8
ais-writer     ais.raw   5         13383          13393          10
```

---

## 5. The configuration of Kafka

### Broker: `docker-compose.yml`

The full block is in Question 6.

| Setting | Value | Meaning |
|---|---|---|
| `KAFKA_PROCESS_ROLES` | `broker,controller` | One process does both jobs (KRaft). |
| `KAFKA_LISTENERS` | Ports 9092, 9093, 29092 | The ports Kafka opens. |
| `KAFKA_ADVERTISED_LISTENERS` | `kafka:9092`, `localhost:29092` | Addresses given to clients: inside Docker, and on your machine. |
| `KAFKA_CONTROLLER_QUORUM_VOTERS` | `1@kafka:9093` | Who votes on cluster metadata. |
| `KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR` | `1` | Required with one broker. |
| `KAFKA_AUTO_CREATE_TOPICS_ENABLE` | `false` | Only `ensure_topics()` creates topics. |
| `KAFKA_LOG_DIRS` | `/var/lib/kafka/data` | Where messages are stored. |

### Clients: `src/ship_analytics/kafka.py`

**File:** [`src/ship_analytics/kafka.py`](../src/ship_analytics/kafka.py#L88), lines 88–107

```python
def producer_config(self, client_id: str) -> dict[str, Any]:
    """Durable, ordered, low-latency producer settings."""
    return {
        **self.client_config(client_id),
        "enable.idempotence": True,  # retries cannot duplicate or reorder within a partition
        "acks": "all",
        "linger.ms": 5,
        "compression.type": "lz4",
        "queue.buffering.max.messages": 200_000,
    }

def consumer_config(self, client_id: str, group_id: str, *, offset_reset: str = "earliest") -> dict[str, Any]:
    """Manually committed consumer settings tuned for low fetch latency."""
    return {
        **self.client_config(client_id),
        "group.id": group_id,
        "enable.auto.commit": False,
        "auto.offset.reset": offset_reset,
        "fetch.wait.max.ms": 20,
        "fetch.min.bytes": 1,
```

| Setting | Why |
|---|---|
| `enable.idempotence` | Producer retries cannot duplicate or reorder messages in a partition. |
| `acks: all` | The broker confirms only when the data is safely written. |
| `linger.ms: 5` | Waits at most 5 ms to batch messages, keeping latency low. |
| `compression.type: lz4` | Fast compression. |
| `enable.auto.commit: False` | The code commits only after a batch is stored. |
| `fetch.wait.max.ms: 20` | The broker answers quickly instead of waiting for more data. |

Connection settings come from `SHIP_KAFKA_*` values in `.env`, for example `SHIP_KAFKA_BROKERS`.

---

## 6. The code regarding the dockerized Kafka

**File:** [`docker-compose.yml`](../docker-compose.yml#L46), lines 46–74

```yaml
kafka:
  # Single-node KRaft broker. For a cluster, add brokers and set SHIP_KAFKA_REPLICATION_FACTOR=3.
  image: apache/kafka:4.2.0
  restart: unless-stopped
  logging: *logging
  ports:
    - "127.0.0.1:29092:29092"
  environment:
    KAFKA_NODE_ID: 1
    KAFKA_PROCESS_ROLES: broker,controller
    KAFKA_LISTENERS: PLAINTEXT://:9092,CONTROLLER://:9093,PLAINTEXT_HOST://:29092
    KAFKA_ADVERTISED_LISTENERS: PLAINTEXT://kafka:9092,PLAINTEXT_HOST://localhost:29092
    KAFKA_LISTENER_SECURITY_PROTOCOL_MAP: CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT,PLAINTEXT_HOST:PLAINTEXT
    KAFKA_CONTROLLER_LISTENER_NAMES: CONTROLLER
    KAFKA_INTER_BROKER_LISTENER_NAME: PLAINTEXT
    KAFKA_CONTROLLER_QUORUM_VOTERS: 1@kafka:9093
    KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR: 1
    KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR: 1
    KAFKA_TRANSACTION_STATE_LOG_MIN_ISR: 1
    KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS: 0
    KAFKA_AUTO_CREATE_TOPICS_ENABLE: "false"
    KAFKA_LOG_DIRS: /var/lib/kafka/data
  volumes:
    - kafka-data:/var/lib/kafka/data
  healthcheck:
    test: ["CMD-SHELL", "/opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list"]
    interval: 10s
    timeout: 10s
    retries: 20
```

| Part | Meaning |
|---|---|
| `image` | The official image, at a fixed version. |
| `restart: unless-stopped` | Docker restarts it if it crashes. |
| `ports` | Port 29092 is open to your machine only. |
| `volumes` | Messages survive container restarts. |
| `healthcheck` | Other services wait until this passes. |

Start only the broker with:

```bash
docker compose up -d kafka
```

---

## 7. Elasticsearch

**Not used.** There is no Elasticsearch service, client or query in this project. Searches run as SQL on TimescaleDB.

Open a database prompt:

```bash
docker compose exec postgres psql -U ship -d ship
```

Latest vessel positions:

```sql
SELECT mmsi, event_time, lat, lon FROM vessel_latest ORDER BY event_time DESC LIMIT 20;
```

Findings by type:

```sql
SELECT type, severity, COUNT(*) FROM anomalies GROUP BY type, severity ORDER BY COUNT(*) DESC;
```

Spark's latest window metrics:

```sql
SELECT window_end, dimensions_json->>'region' AS region, metric_name, value
FROM window_metric ORDER BY window_end DESC LIMIT 30;
```

---

## 8. Logs and visualization

Logs go to standard output as JSON lines, and Docker keeps the last 100 MB per service. Follow a service with:

```bash
docker compose logs -f writer
```

Latency is measured on every position. This code records it in the API:

**File:** [`services/realtime/kafka_feed.py`](../services/realtime/kafka_feed.py#L32), lines 32–50

```python
class LatencyTracker:
    """Rolling milliseconds from receipt at the AISStream socket to publication on the bus."""

    def __init__(self, size: int = 5000) -> None:
        self.samples: deque[float] = deque(maxlen=size)

    def record(self, ms: float) -> None:
        self.samples.append(ms)

    def summary(self) -> dict[str, Any]:
        if not self.samples:
            return {"samples": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None, "max_ms": None}
        s = sorted(self.samples)

        def at(q: float) -> float:
            return round(s[min(len(s) - 1, int(len(s) * q))], 1)

        return {"samples": len(s), "p50_ms": at(0.5), "p95_ms": at(0.95), "p99_ms": at(0.99),
                "max_ms": round(s[-1], 1)}
```

Read it at `GET /api/v1/health/latency`.

| Tool | Address | Shows |
|---|---|---|
| React dashboard | http://localhost:5173 | Map, vessels, findings, investigations, models |
| Health | http://localhost:8000/api/v1/health/ingestion | Feed status and message counts |
| Spark results | `GET /api/v1/fleet/windows` | Rolling metrics per region |
| Metrics | http://localhost:8000/metrics | Prometheus-format API metrics |
| API docs | http://localhost:8000/docs | All endpoints |

There is no Kafka UI, Prometheus server or Grafana in the stack yet.

---

## 9. How Kafka is implemented and how it works

Kafka is a durable, ordered log between programs that create data and programs that use it. Reading a message does not delete it, so consumers can fall behind and catch up.

One position report, step by step:

1. **AISStream** sends a frame over the WebSocket, and the producer stamps `received_at`.
2. **The producer** publishes the untouched frame to `ais.raw`, keyed by MMSI.
3. **Kafka** hashes the key to choose a partition and appends the message to its log file.
4. **The writer** reads a batch, decodes it and validates it.
5. **The writer** stores valid positions in TimescaleDB.
6. **The writer** publishes them to `ais.clean`, sends rejects to `ais.invalid`, and commits its offsets.
7. **The API** reads `ais.clean` and pushes the update to WebSocket clients.
8. **Spark** reads `ais.clean` and updates its 5-minute windows.
9. **Every 30 seconds**, Spark writes changed windows to `window_metric` and `ais.metrics`.

| Failure | What happens |
|---|---|
| Writer stops | Messages wait in Kafka, and it catches up on restart. |
| Database stops | The writer retries and does not commit, so nothing is lost. |
| API stops | Clients reconnect and get a snapshot from the database. |
| Spark stops | It resumes from its checkpoint. |
| Producer stops | Live data is missed while it is down. |
| Broker stops | Producers and consumers wait; stored data survives on the volume. |
| Broker volume lost | Kafka data is lost, as there is one copy. TimescaleDB is unaffected. |
| Bad frame | It goes to `ais.dlq`, and the stream continues. |

## Known limitations

1. **One broker.** There is no broker redundancy until more brokers are added.
2. **No encryption locally.** The code supports `SASL_SSL`, but Compose uses `PLAINTEXT` on a private Docker network.
3. **Validation state is per process.** A second writer works, but each would keep its own recent-position state.
4. **`ais.invalid`, `ais.dlq` and `ais.metrics` have no consumer yet.** They are kept for inspection and later use.
