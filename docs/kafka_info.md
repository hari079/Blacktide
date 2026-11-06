# Kafka in AquaTrace

This document answers the Kafka questions about the project, shows the exact code behind each answer and explains that code. Every code block below is copied directly from the repository, and each one names its file and line numbers.

## Read this first

**AquaTrace has a working Kafka and Spark pipeline, but the live system does not use it.**

The project has two ingestion paths:

| Path | Flow | When it runs |
|---|---|---|
| **Live path** (normal use) | AISStream → `ingest` service → TimescaleDB → API → dashboard | Always. **No Kafka involved.** |
| **Kafka path** (optional) | AISStream → producer → Kafka → Spark → PostgreSQL and more Kafka topics | Only with `docker compose --profile legacy-stream up` |

`docker-compose.yml` itself describes the second path as: *"Legacy Kafka -> Spark path. Superseded by `ingest`"*. The Kafka broker has no profile, so `docker compose up` starts the broker, but nothing sends it data unless the `legacy-stream` profile is on.

If you are asked "does your live demo use Kafka?", the accurate answer is: *"Kafka and Spark are implemented as a scale-out path, but the live deployment writes straight to TimescaleDB because one laptop did not need a broker."*

### Quick answers

| # | Question | Short answer |
|---|---|---|
| 1 | Producer and consumer | 3 source producers write to `ais.raw`. Spark Structured Streaming is the main consumer. Spark also produces to 4 output topics, plus `ais.dlq` on failure. |
| 2 | Partitions and storage | **3 partitions per topic**, replication factor 1. Stored in Docker volume `kafka-data` at `/var/lib/kafka/data`. |
| 3 | Topics, linking, local storage | **9 topics**. Kafka does not link them; the Spark code reads one and writes others. The MMSI message key ties a vessel's records together. |
| 4 | Clusters and metadata | **One-node KRaft cluster** (no ZooKeeper). Inspected with Kafka CLI tools and the `/kafka/offsets` API endpoint. |
| 5 | Kafka configuration | Environment variables in `docker-compose.yml`, plus `SHIP_*` settings in `config.py`. |
| 6 | Dockerized Kafka | The `kafka:` service, image `apache/kafka:4.2.0`. |
| 7 | Elasticsearch | **Not used.** The equivalent queries are SQL/PostGIS on PostgreSQL. |
| 8 | Logs and visualization | Logs go to stdout (`docker compose logs`). Metrics are at `/metrics`. Data is shown in Streamlit and React. There is no Kafka UI, Prometheus server or Grafana. |
| 9 | How Kafka works here | See [Question 9](#9-how-kafka-is-implemented-and-how-it-works). |

### The whole Kafka path

```text
 SOURCES (pick one with SHIP_EVENT_SOURCE)
 ┌───────────────┐  ┌────────────┐  ┌───────────────┐
 │ aisstream.py  │  │ replay.py  │  │ csv_replay.py │      PRODUCERS
 │ live feed     │  │ JSONL file │  │ Danish CSV    │
 └───────┬───────┘  └─────┬──────┘  └───────┬───────┘
         └────────────────┼─────────────────┘
                          │  key = MMSI, value = AisEvent JSON
                          ▼
 ┌────────────────────────────────────────────────────────┐
 │ KAFKA  (one broker, KRaft)     topic ais.raw           │
 │        partition 0 | partition 1 | partition 2         │
 └───────────┬───────────────────────────────┬────────────┘
             │                               │ only after POST /api/v1/agent/kafka/start
             ▼                               ▼
 ┌────────────────────────┐      ┌────────────────────────────┐
 │ SPARK job.py           │      │ KafkaInvestigationConsumer │
 │ main consumer          │      │ group agent-investigation  │
 │ validate → detect      │      └───────┬───────────┬────────┘
 │ → store → publish      │              │           │ on repeated failure
 └───┬───────────────┬────┘              ▼           ▼
     │               │             AI investigation  ais.dlq
     ▼               ▼
 PostgreSQL     ais.clean, ais.invalid,
 (4 tables)     ais.anomaly, ais.prediction, ais.dlq
     │
     ▼
 API → dashboards
```

---

## 1. Producer and Consumer

**Producer:** a program that writes messages to a Kafka topic.
**Consumer:** a program that reads messages from a topic.

### Producers in this project

| Producer | File | `client.id` | Writes to |
|---|---|---|---|
| Live AIS producer | `services/producer/aisstream.py` | `aisstream` | `ais.raw` |
| Sample replay producer | `services/producer/replay.py` | `ais-replay` | `ais.raw` |
| Danish CSV producer | `services/producer/csv_replay.py` | `aisdk-csv-replay` | `ais.raw` |
| Spark sink | `services/stream_processor/job.py` | `spark-sink` | `ais.clean`, `ais.invalid`, `ais.anomaly`, `ais.prediction`, `ais.dlq` |
| Agent producer | `services/kafka_integration.py` | `agent-producer` | `agent.investigations`, `agent.alerts` |
| Agent DLQ producer | `services/kafka_integration.py` | `agent-dlq` | `ais.dlq` |

### Consumers in this project

| Consumer | File | Reads | Group | Status |
|---|---|---|---|---|
| Spark Structured Streaming | `services/stream_processor/job.py` | `ais.raw` | Managed by Spark, not by this code | **Main consumer** |
| `KafkaInvestigationConsumer` | `services/kafka_integration.py` | `ais.raw` | `agent-investigation` | Starts only after `POST /api/v1/agent/kafka/start` |
| Offset diagnostic | `services/api/main.py` | Reads metadata only, no messages | `offset-diagnostic` | Runs on each `GET /kafka/offsets` |
| End-to-end test | `tests/test_e2e_six_events.py` | Output topics | Random `e2e-…` | Test only |

### Producer code: the live AIS producer

This is the main loop. It reads each AISStream message and publishes it to Kafka.

**File:** [`services/producer/aisstream.py`](../services/producer/aisstream.py#L110), lines 110–123

```python
async for raw_message in websocket:
    try:
        decoded = json.loads(raw_message)
        if decoded.get("MessageType") == "SubscriptionConfirmation":
            logger.info("AISStream subscription confirmed")
            continue
        event = normalize_position(decoded)
        if event:
            producer.produce("ais.raw", key=str(event.mmsi), value=event.model_dump_json())
            producer.poll(0)
            counter("aisstream_events_published_total")
    except (KeyError, TypeError, ValueError) as exc:
        counter("aisstream_invalid_messages_total")
        logger.warning("ignored invalid AISStream payload: %s", exc)
```

**What this code does**

| Line | Meaning |
|---|---|
| `async for raw_message in websocket` | Waits for each message from the AISStream WebSocket. |
| `json.loads(raw_message)` | Turns the JSON text into a Python dictionary. |
| `SubscriptionConfirmation` check | The first message only confirms the subscription, so it is skipped. |
| `normalize_position(decoded)` | Converts AISStream's format into the project's `AisEvent` format. Returns `None` for anything other than a position report. |
| `producer.produce("ais.raw", key=..., value=...)` | Queues the message for topic `ais.raw`. |
| `key=str(event.mmsi)` | **The most important part.** The ship's MMSI is the key, so all messages from one ship go to the same partition and stay in order. |
| `value=event.model_dump_json()` | The message body is the event as JSON text. |
| `producer.poll(0)` | Lets the Kafka client handle delivery reports without blocking. |
| `except (KeyError, TypeError, ValueError)` | One bad message is counted and logged. It does not stop the stream. |

`produce()` does not send immediately. It adds the message to an internal buffer, and a background thread sends it to the broker in batches. That is why it is fast.

### The message format

Every message on `ais.raw` follows this schema. It is the contract between producers and consumers.

**File:** [`src/ship_analytics/schemas.py`](../src/ship_analytics/schemas.py#L7), lines 7–21

```python
class AisEvent(BaseModel):
    """Canonical, source-neutral AIS event exchanged on Kafka topics."""

    event_id: str = Field(min_length=8, max_length=200)
    source: Literal["replay", "aisstream", "marine_cadastre", "simulated"]
    mmsi: int = Field(ge=100_000_000, le=999_999_999)
    event_time: datetime
    ingested_at: datetime
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)
    sog_knots: float | None = Field(default=None, ge=0, le=102.2)
    cog_degrees: float | None = Field(default=None, ge=0, lt=360)
    heading_degrees: int | None = Field(default=None, ge=0, le=511)
    nav_status: str | None = Field(default=None, max_length=100)
    vessel_type: str | None = Field(default=None, max_length=100)
```

Pydantic checks these rules when an event is created. For example, `mmsi` must have 9 digits, `latitude` must be between -90 and 90, and `sog_knots` must be between 0 and 102.2. A source that sends an invalid value fails before it reaches Kafka.

The other two producers follow the same pattern. Here is the publishing part of the CSV replay:

**File:** [`services/producer/csv_replay.py`](../services/producer/csv_replay.py#L86), lines 86–93

```python
for event in events_from_csv(path, vessel_limit, preserve_event_time):
    producer.produce("ais.raw", key=str(event.mmsi), value=event.model_dump_json())
    producer.poll(0)
    count += 1
    counter("aisdk_events_published_total")
    time.sleep(1 / rate_per_second)
if producer.flush(30):
    raise RuntimeError("timed out publishing AISDK replay events")
```

The difference is `producer.flush(30)`. A file has an end, so the code waits up to 30 seconds for all queued messages to be delivered and raises an error if any are left.

### Consumer code: Spark reading from Kafka

**File:** [`services/stream_processor/job.py`](../services/stream_processor/job.py#L415), lines 415–430

```python
raw = (
    spark.readStream.format("kafka")
    .option("kafka.bootstrap.servers", settings.kafka_brokers)
    .option("subscribe", "ais.raw")
    .option("startingOffsets", settings.kafka_starting_offset)
)
for option, value in settings.spark_kafka_options().items():
    raw = raw.option(option, value)
raw = raw.load()

query = (
    raw.writeStream
    .foreachBatch(processor.process_event_batch)
    .outputMode("update")
    .option("checkpointLocation", checkpoint_dir)
    .start()
```

**What this code does**

| Line | Meaning |
|---|---|
| `spark.readStream.format("kafka")` | Treats the Kafka topic as an endless table. |
| `kafka.bootstrap.servers` | The broker address (`kafka:9092` in Docker). |
| `subscribe`, `ais.raw` | Reads all partitions of `ais.raw`. |
| `startingOffsets` | Where to begin on the first run. `earliest` means from the oldest stored message. |
| `settings.spark_kafka_options()` | Adds the security options. |
| `foreachBatch(processor.process_event_batch)` | Spark collects new messages into a small batch and calls this function with it. |
| `checkpointLocation` | Where Spark saves its progress, so it can resume after a restart. |
| `.start()` | Starts the stream. It keeps running until it is stopped. |

Spark reads each Kafka partition in parallel. The Compose file runs `spark-submit` without a `--master` option, so Spark runs in local mode on one machine.

### Consumer code: the investigation consumer

This second consumer shows the standard Kafka consumer pattern, and it is the one to look at for consumer groups and manual commits.

**File:** [`services/kafka_integration.py`](../services/kafka_integration.py#L55), lines 55–91

```python
async def start_consumption(self):
    """Start consuming messages from Kafka."""
    config = _kafka_client_config(self.settings, "agent-consumer")
    config.update(
        {
            "group.id": self.group_id,
            "auto.offset.reset": "latest",
            "enable.auto.commit": False,
            "max.poll.interval.ms": 300000,
            "session.timeout.ms": 300000,
            "isolation.level": "read_committed",
        }
    )

    self.consumer = Consumer(config)
    self.consumer.subscribe([self.topic])
    self._dlq_producer = Producer(_kafka_client_config(self.settings, "agent-dlq"))

    logger.info("started consuming topic=%s group=%s", self.topic, self.group_id)

    while True:
        try:
            message = self.consumer.poll(timeout=1.0)
            if message is None:
                continue

            if message.error():
                if message.error().code() == KafkaError._PARTITION_EOF:
                    continue
                logger.error("kafka error: %s", message.error())
                continue

            await self.process_message(message)

        except Exception as e:
            logger.exception("error in kafka consumption: %s", e)
            await asyncio.sleep(1)
```

**What this code does**

| Setting or line | Meaning |
|---|---|
| `group.id` | Consumers with the same group share the partitions between them. |
| `auto.offset.reset: latest` | With no saved position, start from new messages only. |
| `enable.auto.commit: False` | The code decides when a message counts as done. |
| `session.timeout.ms: 300000` | The broker waits up to 5 minutes before deciding this consumer has died. |
| `subscribe([self.topic])` | Joins the group and receives partitions of `ais.raw`. |
| `poll(timeout=1.0)` | Asks for the next message and waits up to 1 second. |
| `_PARTITION_EOF` | Means "end of partition for now". This is normal, not an error. |

The offset is committed only after the message has been processed:

**File:** [`services/kafka_integration.py`](../services/kafka_integration.py#L93), lines 93–132

```python
async def process_message(self, message):
    """Process a Kafka message with retry and dead-letter handling."""
    last_exc: Exception | None = None
    for attempt in range(1, self.settings.kafka_max_retries + 1):
        try:
            raw_value = message.value().decode("utf-8")
            event_data = json.loads(raw_value)
            event = AisEvent(**event_data)

            investigation_triggers = await self.check_investigation_triggers(event)
            if investigation_triggers:
                logger.info("investigation triggered vessel=%s", event.mmsi)
                await self.trigger_investigation(event, investigation_triggers)

            await self.store_event_for_analysis(event)

            try:
                self.consumer.commit(message)
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning("commit failed: %s", exc)
            counter("kafka_messages_processed_total", labels={"topic": self.topic})
            return
        except Exception as exc:
            last_exc = exc
            logger.warning(
                "process attempt %d/%d failed: %s",
                attempt,
                self.settings.kafka_max_retries,
                exc,
            )
            await asyncio.sleep(min(2 ** attempt, 8))

    # Exhausted retries -> dead letter.
    logger.error("message failed after retries; sending to DLQ: %s", last_exc)
    self._send_to_dlq(message, last_exc)
    try:
        self.consumer.commit(message)
    except Exception:  # pragma: no cover - defensive
        pass
    counter("kafka_messages_dlq_total", labels={"topic": self.topic})
```

This gives **at-least-once** delivery. If the consumer crashes after processing a message but before committing, the message is read again after restart. No message is lost, but a message can be processed twice. After 3 failed attempts, with a growing wait between them, the message goes to the dead-letter topic `ais.dlq` so one bad message cannot block the stream.

---

## 2. How many partitions, and where are you storing

**Each topic has 3 partitions (0, 1, 2) and replication factor 1.** That means one copy of each partition, stored on the one broker.

The number comes from the code that creates the topics:

**File:** [`src/ship_analytics/kafka.py`](../src/ship_analytics/kafka.py#L16), lines 16–28

```python
def ensure_topics(bootstrap_servers: str) -> None:
    """Create local development topics if they do not already exist."""

    client = AdminClient({"bootstrap.servers": bootstrap_servers})
    futures = client.create_topics(
        [NewTopic(name, num_partitions=3, replication_factor=1) for name in TOPICS]
    )
    for name, future in futures.items():
        try:
            future.result()
        except Exception as exc:  # Kafka returns an error when the topic already exists.
            if "TOPIC_ALREADY_EXISTS" not in str(exc):
                raise RuntimeError(f"could not create topic {name}") from exc
```

**What this code does**

| Line | Meaning |
|---|---|
| `AdminClient(...)` | A Kafka client for admin work such as creating topics. |
| `NewTopic(name, num_partitions=3, replication_factor=1)` | Defines each topic with 3 partitions and 1 copy. |
| `client.create_topics(...)` | Sends the request and returns one result per topic. |
| `future.result()` | Waits for that topic's result. |
| `TOPIC_ALREADY_EXISTS` check | Makes the function safe to run many times. Any other error stops the program. |

The producers call `ensure_topics()` when they start, so the topics exist before the first message is sent.

**Why 3 partitions?** Partitions are what allow parallel work. With 3 partitions, up to 3 consumers in a group can work at once. Order is only guaranteed inside one partition, which is why the MMSI key matters.

**Why replication factor 1?** There is only one broker, so a second copy has nowhere to go. It also means there is no fault tolerance: if that broker's disk is lost, the data is lost.

**How a message picks a partition:** the Kafka client hashes the key and uses the result to choose one of the 3 partitions. The same MMSI always gives the same partition while the partition count stays at 3.

### Where the data is stored

Compose tells Kafka to store data in `/var/lib/kafka/data` inside the container, and mounts a named Docker volume there so the data survives a container restart:

**File:** [`docker-compose.yml`](../docker-compose.yml#L36), lines 36–38

```yaml
  KAFKA_LOG_DIRS: /var/lib/kafka/data
volumes:
  - kafka-data:/var/lib/kafka/data
```

Inside that folder, each partition has its own directory, such as `ais.raw-0`, `ais.raw-1` and `ais.raw-2`. Each directory holds log segment files: `.log` files contain the messages, and `.index` and `.timeindex` files help Kafka find them.

No retention settings are configured, so Kafka's default applies: messages are kept for **7 days** (`log.retention.hours=168`).

---

## 3. How many topics, how are they linked, and local storage

There are **9 topics**, all defined in one place:

**File:** [`src/ship_analytics/kafka.py`](../src/ship_analytics/kafka.py#L3), lines 3–13

```python
TOPICS = (
    "ais.raw",
    "ais.clean",
    "ais.invalid",
    "ais.anomaly",
    "ais.prediction",
    "ais.alert",
    "ais.dlq",
    "agent.investigations",
    "agent.alerts",
)
```

| Topic | Purpose | Written by | Read by |
|---|---|---|---|
| `ais.raw` | Every incoming AIS position | The 3 source producers | Spark, investigation consumer |
| `ais.clean` | Events that passed validation | Spark | Only the end-to-end test |
| `ais.invalid` | Events that failed validation | Spark | Only the end-to-end test |
| `ais.anomaly` | Detected anomalies | Spark | Only the end-to-end test |
| `ais.prediction` | Trajectory forecasts (if `SHIP_ENABLE_PREDICTION=true`) | Spark | Only the end-to-end test |
| `ais.dlq` | Messages that could not be delivered or processed | Spark, investigation consumer | Nothing yet (kept for inspection) |
| `ais.alert` | Reserved for alerts | **Nothing yet** | **Nothing yet** |
| `agent.investigations` | Investigation results | Agent producer, via API call | Nothing yet |
| `agent.alerts` | Investigation alerts | Agent producer, via API call | Nothing yet |

So `ais.raw` and the four Spark output topics carry the main flow, and the others are for failures, later use or the agent API. Results reach users through PostgreSQL, not through the output topics.

### How topics are linked

Kafka topics are independent. Kafka has no feature that connects one topic to another. **They are linked by application code**, here Spark's `process_event_batch`, which reads `ais.raw` and writes to the other topics:

**File:** [`services/stream_processor/job.py`](../services/stream_processor/job.py#L323), lines 323–369

```python
def process_event_batch(self, batch_df: DataFrame, _: int) -> None:
    """Process a batch of events through the full pipeline."""
    t0 = datetime.now(UTC)
    clean_df, invalid_df = self.validate_events(batch_df)

    # Invalid payloads are a business-data sink, distinct from the infrastructure DLQ.
    for row in invalid_df.toLocalIterator():
        self._publish(
            "ais.invalid",
            None,
            {"event": row.asDict() if hasattr(row, "asDict") else str(row)},
        )

    events = []
    for row in clean_df.select(*EVENT_SCHEMA.fieldNames()).toLocalIterator():
        event = AisEvent(
            event_id=row[0],
            source=row[1],
            mmsi=row[2],
            event_time=_as_utc(row[3]),
            ingested_at=_as_utc(row[4]),
            latitude=row[5],
            longitude=row[6],
            sog_knots=row[7],
            cog_degrees=row[8],
            heading_degrees=row[9],
            nav_status=row[10],
            vessel_type=row[11],
        )
        events.append(event)

    batch_anomalies = self.detect_and_categorize_anomalies(events)
    self.calculate_window_metrics(events)
    self.upsert_to_postgis(clean_df, 0)
    self.persist_anomalies(batch_anomalies)

    # Publish clean events to ais.clean sink.
    for event in events:
        self._publish("ais.clean", str(event.mmsi), event.model_dump(mode="json"))

    # Publish detected anomalies to the canonical ais.anomaly sink.
    for anomaly in batch_anomalies:
        self._publish(
            "ais.anomaly",
            str(getattr(anomaly, "mmsi", None)),
            anomaly.to_dict() if hasattr(anomaly, "to_dict") else {"anomaly": str(anomaly)},
        )
```

**What this code does, in order**

1. `validate_events` splits the batch into clean and invalid events.
2. Each invalid event goes to `ais.invalid`.
3. Clean rows become `AisEvent` objects.
4. Anomaly rules run on them.
5. Clean events are saved to PostgreSQL, followed by the anomalies.
6. Clean events are published to `ais.clean`, keyed by MMSI.
7. Anomalies are published to `ais.anomaly`, also keyed by MMSI.

Three things connect a record across the pipeline:

- **The topic flow:** `ais.raw` → Spark → output topics.
- **The MMSI key:** the same vessel key is used on `ais.raw`, `ais.clean`, `ais.anomaly` and `ais.prediction`.
- **`event_id`:** the same ID is carried from the raw message into `ais.clean` and the database.

Validation looks like this:

**File:** [`services/stream_processor/job.py`](../services/stream_processor/job.py#L156), lines 156–172

```python
def validate_events(self, raw: DataFrame) -> tuple[DataFrame, DataFrame]:
    """Parse and validate AIS events from Kafka."""
    parsed = raw.select(from_json(col("value").cast("string"), EVENT_SCHEMA).alias("event"))
    events = parsed.select("event.*")

    condition = (
        col("event_id").isNotNull()
        & col("mmsi").between(100_000_000, 999_999_999)
        & col("latitude").between(-90, 90)
        & col("longitude").between(-180, 180)
        & (col("sog_knots").isNull() | col("sog_knots").between(0, 102.2))
    )

    invalid = events.where(~condition).withColumn("validation_error", lit("schema or range validation failed"))
    clean = events.where(condition).withWatermark("event_time", "10 minutes").dropDuplicates(["event_id"])

    return clean, invalid
```

`from_json` parses the Kafka message body using a fixed schema. `condition` is the validity test. Rows that fail go to `invalid`, and rows that pass go to `clean`.

### Local storage

| What | Where | Docker volume |
|---|---|---|
| Kafka messages | `/var/lib/kafka/data` in the `kafka` container | `kafka-data` |
| Kafka cluster metadata | The same folder (`__cluster_metadata-0`) | `kafka-data` |
| Saved consumer offsets | Internal topic `__consumer_offsets` | `kafka-data` |
| Spark's reading position | `/opt/ship/checkpoints` in the `spark` container | `spark-checkpoints-v2` |
| Processed results | PostgreSQL tables | `timescale-data` |

Spark writes to these four PostgreSQL tables: `ais_event_clean`, `vessel_latest`, `vessel_track_point` and `anomaly`. The insert into `ais_event_clean` uses `ON CONFLICT (event_id) DO NOTHING`, so a repeated event is not stored twice:

**File:** [`services/stream_processor/job.py`](../services/stream_processor/job.py#L236), lines 236–241

```sql
INSERT INTO ais_event_clean (
    event_id, source, mmsi, event_time, ingested_at,
    geom, sog_knots, cog_degrees, heading_degrees,
    nav_status, vessel_type
) VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s, %s, %s, %s, %s)
ON CONFLICT (event_id) DO NOTHING
```

---

## 4. How are you looking at clusters and metadata

**The Kafka cluster is one node.** That one Kafka process is both the broker (stores messages) and the controller (manages cluster metadata). This is **KRaft mode**, where Kafka manages its own metadata, so there is no ZooKeeper.

These settings define it:

**File:** [`docker-compose.yml`](../docker-compose.yml#L24), lines 24–25

```yaml
KAFKA_NODE_ID: 1
KAFKA_PROCESS_ROLES: broker,controller
```

**File:** [`docker-compose.yml`](../docker-compose.yml#L31), line 31

```yaml
KAFKA_CONTROLLER_QUORUM_VOTERS: 1@kafka:9093
```

`1@kafka:9093` means "node 1, at host `kafka`, port 9093". With one voter, that node is always the controller.

### Viewing metadata with Kafka's tools

Start Kafka first (`docker compose up -d kafka`), then run these commands from the project folder. The tools ship inside the container.

List all topics:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list
```

Show partitions, leader and replicas for a topic:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic ais.raw
```

Based on the configuration, this should report `PartitionCount: 3` and `ReplicationFactor: 1`, with partitions 0, 1 and 2 all having `Leader: 1`, `Replicas: 1` and `Isr: 1`. ISR means "in-sync replicas". The output below is the expected form; it was **not captured from a running broker**:

```text
Topic: ais.raw  PartitionCount: 3  ReplicationFactor: 1
    Topic: ais.raw  Partition: 0  Leader: 1  Replicas: 1  Isr: 1
    Topic: ais.raw  Partition: 1  Leader: 1  Replicas: 1  Isr: 1
    Topic: ais.raw  Partition: 2  Leader: 1  Replicas: 1  Isr: 1
```

Show the KRaft cluster status:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-metadata-quorum.sh --bootstrap-server localhost:9092 describe --status
```

List consumer groups:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 --list
```

Show a group's position and lag (lag means how far behind it is):

```bash
docker compose exec kafka /opt/kafka/bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group agent-investigation
```

Read the first 5 messages of a topic:

```bash
docker compose exec kafka /opt/kafka/bin/kafka-console-consumer.sh --bootstrap-server localhost:9092 --topic ais.raw --from-beginning --max-messages 5 --property print.key=true
```

Show the files for a partition:

```bash
docker compose exec kafka ls -la /var/lib/kafka/data/ais.raw-0
```

The topics exist only after a producer has run at least once, because `ensure_topics()` is what creates them.

### Viewing metadata from code

The API has an endpoint that reads partition metadata and offsets:

**File:** [`services/api/main.py`](../services/api/main.py#L559), lines 559–576

```python
metadata = consumer.list_topics("ais.raw", timeout=5)
topic = metadata.topics.get("ais.raw")
if topic is None:
    return {"topic": "ais.raw", "partitions": [], "error": "topic not found"}
partitions = []
for pid in topic.partitions:
    tp = TopicPartition("ais.raw", pid)
    low, high = consumer.get_watermark_offsets(tp, timeout=5)
    committed = consumer.committed([tp], timeout=5)[0].offset
    partitions.append(
        {
            "partition": pid,
            "low_watermark": low,
            "high_watermark": high,
            "committed_offset": committed,
        }
    )
return {"topic": "ais.raw", "partitions": partitions}
```

**What this code does**

| Line | Meaning |
|---|---|
| `list_topics("ais.raw")` | Asks the broker for the topic's metadata, including its partitions. |
| `get_watermark_offsets(tp)` | Returns `low` (the oldest stored offset) and `high` (the next offset to be written). `high` minus `low` is roughly the number of messages stored in that partition. |
| `committed([tp])` | Returns the offset saved by group `offset-diagnostic`. |

**Limitation:** `committed_offset` here is not Spark's position. Nothing commits offsets for `offset-diagnostic`, and Spark keeps its position in its checkpoint folder. Use this endpoint for partition counts and message counts, not for Spark's lag.

There is also `GET /api/v1/agent/kafka/status`, which reports whether the investigation consumer and producer are active:

**File:** [`services/kafka_integration.py`](../services/kafka_integration.py#L374), lines 374–381

```python
async def get_kafka_status() -> dict[str, Any]:
    """Get Kafka integration status."""
    return {
        "consumer_active": kafka_consumer.consumer is not None,
        "producer_active": kafka_producer.producer is not None,
        "active_investigations": len(kafka_consumer.active_investigations),
        "topic": kafka_consumer.topic,
        "group_id": kafka_consumer.group_id,
```

**Note:** "clusters" in this answer means Kafka clusters. The vessel clusters on the Live Map are unrelated. They are map groupings built by the API.

---

## 5. The configuration of Kafka

Configuration lives in three places.

### Broker configuration: `docker-compose.yml`

See the full block in [Question 6](#6-the-code-regarding-the-dockerized-kafka).

| Setting | Value | Meaning |
|---|---|---|
| `KAFKA_NODE_ID` | `1` | This node's ID. |
| `KAFKA_PROCESS_ROLES` | `broker,controller` | One process does both jobs (KRaft). |
| `KAFKA_LISTENERS` | Ports 9092, 9093, 29092 | The ports Kafka opens. |
| `KAFKA_ADVERTISED_LISTENERS` | `kafka:9092`, `localhost:29092` | The addresses Kafka tells clients to connect to. |
| `KAFKA_LISTENER_SECURITY_PROTOCOL_MAP` | All `PLAINTEXT` | No encryption or login (local development only). |
| `KAFKA_CONTROLLER_LISTENER_NAMES` | `CONTROLLER` | The listener used for controller traffic. |
| `KAFKA_INTER_BROKER_LISTENER_NAME` | `PLAINTEXT` | The listener brokers use with each other. |
| `KAFKA_CONTROLLER_QUORUM_VOTERS` | `1@kafka:9093` | Who votes on cluster metadata. |
| `KAFKA_OFFSETS_TOPIC_REPLICATION_FACTOR` | `1` | Required with one broker (the default of 3 would fail). |
| `KAFKA_TRANSACTION_STATE_LOG_REPLICATION_FACTOR` | `1` | Same reason. |
| `KAFKA_TRANSACTION_STATE_LOG_MIN_ISR` | `1` | Same reason. |
| `KAFKA_GROUP_INITIAL_REBALANCE_DELAY_MS` | `0` | Consumer groups start without the usual delay. |
| `KAFKA_LOG_DIRS` | `/var/lib/kafka/data` | Where messages are stored. |

**Why two addresses?** Programs inside Docker reach the broker at `kafka:9092`. Programs on your laptop use `localhost:29092`. The broker must give each client an address that works from where that client is running.

### Application configuration: `src/ship_analytics/config.py`

Settings are read from `SHIP_*` environment variables or the `.env` file:

**File:** [`src/ship_analytics/config.py`](../src/ship_analytics/config.py#L10), lines 10–12

```python
model_config = SettingsConfigDict(env_file=".env", env_prefix="SHIP_", extra="ignore")

kafka_brokers: str = "localhost:29092"
```

**File:** [`src/ship_analytics/config.py`](../src/ship_analytics/config.py#L28), lines 28–29

```python
checkpoint_dir: str = "checkpoints"
kafka_starting_offset: str = "earliest"
```

**File:** [`src/ship_analytics/config.py`](../src/ship_analytics/config.py#L32), lines 32–39

```python
# Kafka security (PLAINTEXT for local dev; SASL_SSL for prod)
kafka_security_protocol: str = "PLAINTEXT"
kafka_sasl_mechanism: str | None = None
kafka_sasl_username: str | None = None
kafka_sasl_password: str | None = None
kafka_ssl_ca_location: str | None = None
kafka_ssl_truststore_location: str | None = None
kafka_ssl_truststore_password: str | None = None
```

**File:** [`src/ship_analytics/config.py`](../src/ship_analytics/config.py#L51), lines 51–53

```python
# Consumer retry / DLQ
kafka_max_retries: int = 3
kafka_dlq_topic: str = "ais.dlq"
```

For example, `SHIP_KAFKA_BROKERS` sets `kafka_brokers`, and the Compose file sets it to `kafka:9092` for containers.

Outside local development, the code refuses to start without encrypted Kafka:

**File:** [`src/ship_analytics/config.py`](../src/ship_analytics/config.py#L76), lines 76–85

```python
if self.kafka_security_protocol not in {"SSL", "SASL_SSL"}:
    raise ValueError("non-local environments require SSL or SASL_SSL for Kafka")
if not self.kafka_ssl_ca_location:
    raise ValueError("non-local environments require SHIP_KAFKA_SSL_CA_LOCATION")
if not self.kafka_ssl_truststore_location or not self.kafka_ssl_truststore_password:
    raise ValueError("non-local Spark requires Kafka SSL truststore location and password")
if self.kafka_security_protocol == "SASL_SSL" and not all(
    [self.kafka_sasl_mechanism, self.kafka_sasl_username, self.kafka_sasl_password]
):
    raise ValueError("SASL_SSL requires Kafka SASL mechanism, username, and password")
```

### Client configuration

The producer and consumer settings are in the code shown in Question 1. Settings the project does **not** set use the Kafka client's defaults. For the producer, that includes `acks`, batching and compression.

### Settings left at Kafka's defaults

| Setting | Default | Effect here |
|---|---|---|
| `log.retention.hours` | `168` | Messages are kept for 7 days. |
| `log.retention.bytes` | `-1` | No size limit. |
| `auto.create.topics.enable` | `true` | Writing to a missing topic creates it. |
| `num.partitions` | `1` | A topic created that way gets **1** partition, not 3. |

That last row matters. The agent producer does not call `ensure_topics()`, so if `agent.alerts` does not exist yet, it would be auto-created with 1 partition. A source producer running first avoids this.

---

## 6. The code regarding the dockerized Kafka

### The Kafka service

**File:** [`docker-compose.yml`](../docker-compose.yml#L19), lines 19–43

```yaml
kafka:
  image: apache/kafka:4.2.0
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
    KAFKA_LOG_DIRS: /var/lib/kafka/data
  volumes:
    - kafka-data:/var/lib/kafka/data
  healthcheck:
    test: ["CMD-SHELL", "/opt/kafka/bin/kafka-topics.sh --bootstrap-server localhost:9092 --list"]
    interval: 10s
    timeout: 10s
    retries: 20
```

**What this code does**

| Part | Meaning |
|---|---|
| `image: apache/kafka:4.2.0` | The official Apache Kafka image, with a fixed version. |
| `ports: "127.0.0.1:29092:29092"` | Opens port 29092 to your laptop only, not to the network. Port 9092 stays inside Docker. |
| `environment:` | The broker settings explained in Question 5. |
| `volumes:` | Keeps messages in the `kafka-data` volume. |
| `healthcheck:` | Every 10 seconds, runs `kafka-topics.sh --list`. If it succeeds, Kafka is healthy. |

Other services wait for this health check before starting.

### The producer service

**File:** [`docker-compose.yml`](../docker-compose.yml#L190), lines 190–220

```yaml
producer:
  profiles: ["legacy-stream"]
  image: ship-analytics:production
  build:
    context: .
    dockerfile: Dockerfile
  command:
    - /bin/sh
    - -ec
    - |
      case "$$SHIP_EVENT_SOURCE" in
        aisstream) exec python -m services.producer.aisstream ;;
        static) exec python -m services.producer.csv_replay --file data/aisdk-2026-11-01/aisdk-2026-11-01.csv --vessels "$$SHIP_STATIC_VESSELS" --rate "$$SHIP_STATIC_RATE" ;;
        replay) exec python -m services.producer.replay --file data/sample/ais_events.jsonl --rate 2 --loop ;;
        *) echo "SHIP_EVENT_SOURCE must be aisstream, static, or replay" >&2; exit 64 ;;
      esac
  environment:
    SHIP_KAFKA_BROKERS: kafka:9092
    SHIP_JWT_SECRET: ${SHIP_JWT_SECRET:?Set SHIP_JWT_SECRET in .env}
    SHIP_ENVIRONMENT: local
    SHIP_EVENT_SOURCE: ${SHIP_EVENT_SOURCE:-aisstream}
    SHIP_AISSTREAM_API_KEY: ${SHIP_AISSTREAM_API_KEY:-}
    SHIP_AISSTREAM_BBOX: ${SHIP_AISSTREAM_BBOX:-25.603,-80.208,25.835,-79.879}
    SHIP_STATIC_VESSELS: ${SHIP_STATIC_VESSELS:-1000}
    SHIP_STATIC_RATE: ${SHIP_STATIC_RATE:-200}
  depends_on:
    kafka:
      condition: service_healthy
  volumes:
    - ./data/aisdk-2026-11-01:/app/data/aisdk-2026-11-01:ro
  restart: unless-stopped
```

**What this code does**

| Part | Meaning |
|---|---|
| `profiles: ["legacy-stream"]` | Starts only when that profile is requested. |
| `case "$$SHIP_EVENT_SOURCE"` | Chooses which of the 3 producers to run. The default is `aisstream`. |
| `SHIP_KAFKA_BROKERS: kafka:9092` | Connects using the internal Docker address. |
| `depends_on … service_healthy` | Waits for Kafka's health check to pass. |
| `restart: unless-stopped` | Docker restarts it if it crashes. |

### The Spark service

**File:** [`docker-compose.yml`](../docker-compose.yml#L165), lines 165–188

```yaml
spark:
  profiles: ["legacy-stream"]
  build:
    context: .
    dockerfile: Dockerfile.spark
  command:
    - spark-submit
    - --packages
    - org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.5
    - /opt/ship/services/stream_processor/job.py
  environment:
    SHIP_DATABASE_URL: postgresql://ship:ship_dev_password@postgres:5432/ship
    SHIP_KAFKA_BROKERS: kafka:9092
    SHIP_JWT_SECRET: ${SHIP_JWT_SECRET:?Set SHIP_JWT_SECRET in .env}
    SHIP_ENVIRONMENT: local
    SHIP_CHECKPOINT_DIR: /opt/ship/checkpoints
    SHIP_KAFKA_STARTING_OFFSET: earliest
  depends_on:
    postgres:
      condition: service_healthy
    kafka:
      condition: service_healthy
  volumes:
    - spark-checkpoints-v2:/opt/ship/checkpoints
```

**What this code does**

| Part | Meaning |
|---|---|
| `spark-submit` | The command that runs a Spark job. |
| `--packages org.apache.spark:spark-sql-kafka-0-10_2.12:3.5.5` | Downloads Spark's Kafka connector at startup. |
| `SHIP_CHECKPOINT_DIR` | Where Spark saves progress, mounted on a named volume. |
| `SHIP_KAFKA_STARTING_OFFSET: earliest` | Reads from the oldest stored message on the first run. |

### The Docker volume

**File:** [`docker-compose.yml`](../docker-compose.yml#L222), lines 222–229

```yaml
volumes:
  timescale-data:
  photo-cache:
  # Old PostGIS-only volume (held the 6-row replay sample). Kept so nothing is lost; unused.
  postgres-data:
  spark-checkpoints:
  spark-checkpoints-v2:
  kafka-data:
```

### Python client dependency

Python programs talk to Kafka through `confluent-kafka`, declared in `pyproject.toml`:

**File:** [`pyproject.toml`](../pyproject.toml#L12), line 12

```toml
"confluent-kafka>=2.6,<3",
```

### How to run it

Start the whole Kafka path:

```bash
docker compose --profile legacy-stream up -d
```

Start only the broker:

```bash
docker compose up -d kafka
```

Stop everything:

```bash
docker compose --profile legacy-stream stop
```

---

## 7. Elasticsearch

**Elasticsearch is not used in this project.** No Elasticsearch service, client library or query exists in the code. Do not present Elasticsearch queries as part of this system.

Searches and analytics run as **SQL on PostgreSQL**, with PostGIS for locations and TimescaleDB for time-series data. These are the equivalent queries.

Latest position of the 20 most recently updated vessels:

```sql
SELECT mmsi, event_time, ST_Y(geom) AS latitude, ST_X(geom) AS longitude
FROM vessel_latest
ORDER BY event_time DESC
LIMIT 20;
```

Every clean event from the Kafka path for one vessel:

```sql
SELECT event_id, mmsi, event_time, sog_knots
FROM ais_event_clean
WHERE mmsi = 249017000
ORDER BY event_time;
```

Anomalies from the Kafka path, by type and severity:

```sql
SELECT anomaly_type, severity, COUNT(*)
FROM anomaly
GROUP BY anomaly_type, severity
ORDER BY COUNT(*) DESC;
```

Anomalies from the live path:

```sql
SELECT type, severity, COUNT(*)
FROM anomalies
GROUP BY type, severity
ORDER BY COUNT(*) DESC;
```

The singular table `anomaly` is written by Spark. The plural table `anomalies` is written by the live analytics worker.

To run a query, first open a database prompt:

```bash
docker compose exec postgres psql -U ship -d ship
```

---

## 8. Logs and visualization

### Logs

All services log to standard output, and Docker collects it.

Follow the Kafka broker's logs:

```bash
docker compose logs -f kafka
```

Follow Spark's logs:

```bash
docker compose logs -f spark
```

Follow the producer's logs:

```bash
docker compose logs -f producer
```

The logging setup is shared by the Python services:

**File:** [`src/ship_analytics/logging.py`](../src/ship_analytics/logging.py#L35), lines 35–69

```python
class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, cid, msg (+ exc)."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "cid": getattr(record, "correlation_id", "-"),
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO", fmt: str | None = None) -> None:
    """Configure the root logger. ``fmt="json"`` (or LOG_FORMAT=json) emits JSON lines."""
    import os

    fmt = (fmt or os.getenv("LOG_FORMAT") or os.getenv("SHIP_LOG_FORMAT") or "text").lower()
    root = logging.getLogger()
    root.setLevel(level.upper())
    # Avoid duplicate handlers on re-init.
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.addFilter(CorrelationFilter())
    formatter: logging.Formatter = (
        JsonFormatter()
        if fmt == "json"
        else logging.Formatter("%(asctime)s %(levelname)s [%(name)s] cid=%(correlation_id)s %(message)s")
    )
    handler.setFormatter(formatter)
    root.addHandler(handler)
```

**What this code does**

| Part | Meaning |
|---|---|
| `JsonFormatter` | Writes each log entry as one JSON object when `LOG_FORMAT=json` or `SHIP_LOG_FORMAT=json` is set. |
| Default format | Plain text: time, level, logger name, correlation ID and message. |
| `cid` / `correlation_id` | An ID that links log lines from the same request. |
| `StreamHandler(sys.stdout)` | Sends logs to standard output. |

**Limitation:** `job.py` never calls `configure_logging()`, so Python's default level (`WARNING`) applies. Spark's retry warnings appear, but lines logged with `logger.info`, such as `processed batch clean=…`, are probably hidden.

### Metrics

The code counts events in memory:

**File:** [`src/ship_analytics/metrics.py`](../src/ship_analytics/metrics.py#L16), lines 16–25

```python
def counter(name: str, value: float = 1.0, labels: dict[str, str] | None = None) -> None:
    key = _labelled(name, labels)
    with _lock:
        _counters[key] = _counters.get(key, 0.0) + value


def histogram(name: str, value: float, labels: dict[str, str] | None = None) -> None:
    key = _labelled(name, labels)
    with _lock:
        _histograms.setdefault(key, []).append(value)
```

The API shows them in Prometheus text format:

**File:** [`services/api/main.py`](../services/api/main.py#L471), lines 471–476

```python
@app.get("/metrics")
async def metrics() -> str:
    """Expose in-process metrics in Prometheus text format."""
    from fastapi.responses import PlainTextResponse

    return PlainTextResponse(render_metrics(), media_type="text/plain")
```

| Metric | Counted in |
|---|---|
| `aisstream_events_published_total` | Live producer |
| `aisstream_invalid_messages_total` | Live producer |
| `aisstream_reconnects_total` | Live producer |
| `aisdk_events_published_total` | CSV producer |
| `kafka_sink_messages_total`, `kafka_sink_retry_total`, `kafka_sink_failure_total` | Spark |
| `spark_batch_duration_ms` | Spark |
| `kafka_messages_processed_total`, `kafka_messages_dlq_total` | Investigation consumer, Spark |

**Limitation:** these counters live in the memory of each process. `GET /metrics` on the API shows only the API process's values. Counters from the separate producer and Spark processes do not appear there. Also, no Prometheus or Grafana service is included, even though some older project documents mention them.

### Visualization

There is **no Kafka-specific UI**, such as Kafka UI or AKHQ. Data is shown after it reaches the database:

| Tool | URL | Shows |
|---|---|---|
| Streamlit dashboard | http://localhost:8501 | Fleet map, activity, tables, query assistant |
| React dashboard | http://localhost:5173 | Command overview, Live Map, vessels, anomalies, investigations, models |
| 3D force graph | http://localhost:8000/force-graph/ | Vessels that are close to each other |
| API docs | http://localhost:8000/docs | All endpoints |

The route is Kafka → Spark → PostgreSQL → API → dashboard. The dashboards never read Kafka directly. The React dashboard is not a Compose service, so it starts separately with `npm --prefix frontend run dev`.

---

## 9. How Kafka is implemented and how it works

### The idea

Kafka is a durable, ordered log that sits between programs that create data and programs that use it. Producers append messages to the end. Consumers read at their own pace and remember how far they got. Reading a message does not delete it.

This decoupling is the reason to use it. If Spark stops, producers keep writing, and Spark catches up when it returns.

| Term | Meaning here |
|---|---|
| **Broker** | The Kafka server. There is one. |
| **Topic** | A named stream, such as `ais.raw`. |
| **Partition** | One ordered part of a topic. Each topic has 3. |
| **Offset** | A message's position in its partition. |
| **Key** | The value that chooses the partition. Here it is the MMSI. |
| **Consumer group** | Consumers sharing the work of reading a topic. |
| **Replication factor** | How many copies of each partition exist. Here, 1. |
| **KRaft** | Kafka's built-in way of managing cluster metadata. |

### One message, step by step

This follows one position report from a ship through the whole Kafka path.

**Step 1: The ship broadcasts.** A vessel sends its position by AIS, and AISStream delivers it over a WebSocket.

**Step 2: The producer normalises it.** `normalize_position()` turns it into an `AisEvent`, with an `event_id` and two timestamps. Pydantic validates it.

**Step 3: Topics are ready.** At startup, the producer called `ensure_topics()`, so `ais.raw` exists with 3 partitions.

**Step 4: The producer publishes it.** `producer.produce("ais.raw", key=mmsi, value=json)` queues the message. The client hashes the key to choose partition 0, 1 or 2 and sends it to the broker.

**Step 5: Kafka stores it.** The broker appends the message to that partition's log file in `/var/lib/kafka/data` and gives it the next offset.

**Step 6: Spark reads a batch.** Spark checks for new offsets in all partitions and reads them as one small batch. Each message arrives as bytes, with its key, topic, partition and offset.

**Step 7: Spark validates it.** `from_json` parses the JSON. Invalid rows go to `ais.invalid`.

**Step 8: Spark processes it.** `AnomalyDetector` checks the event against the vessel's previous state. If `SHIP_ENABLE_PREDICTION=true`, predictions are made too.

**Step 9: Spark stores the results.** Rows are written to `ais_event_clean`, `vessel_latest` and `vessel_track_point`, and anomalies to `anomaly`.

**Step 10: Spark publishes the results.** The event goes to `ais.clean`, anomalies to `ais.anomaly` and predictions to `ais.prediction`.

**Step 11: Spark saves progress.** Spark records the finished batch in its checkpoint folder, so a restart continues from the right offset.

**Step 12: Users see it.** The API reads PostgreSQL, and the dashboards display the result.

### What happens when something fails

Spark's sink code retries each publish:

**File:** [`services/stream_processor/job.py`](../services/stream_processor/job.py#L96), lines 96–126

```python
def _publish(self, topic: str, key: str | None, value: dict[str, Any]) -> None:
    """Publish a required output, retrying before failing the Spark batch."""
    payload = json.dumps(value, default=str)
    last_error: Exception | None = None
    for attempt in range(1, self.settings.kafka_max_retries + 1):
        delivery_error: list[Exception] = []

        def delivered(error, _message) -> None:
            if error is not None:
                delivery_error.append(error)

        try:
            self._producer.produce(topic, key=key, value=payload, on_delivery=delivered)
            pending = self._producer.flush(10)
            if pending == 0 and not delivery_error:
                counter("kafka_sink_messages_total", labels={"topic": topic})
                return
            last_error = KafkaSinkError(
                f"Kafka delivery did not complete for topic {topic} (pending={pending})"
            )
        except Exception as exc:  # pragma: no cover - broker/network dependent
            last_error = exc

        counter("kafka_sink_retry_total", labels={"topic": topic})
        logger.warning("kafka sink retry topic=%s attempt=%d", topic, attempt)
        time.sleep(min(2 ** (attempt - 1), 8))

    if topic != self.settings.kafka_dlq_topic:
        self._publish_dlq(topic, key, payload, last_error)
    counter("kafka_sink_failure_total", labels={"topic": topic})
    raise KafkaSinkError(f"required Kafka output failed for topic {topic}") from last_error
```

**What this code does**

| Line | Meaning |
|---|---|
| `on_delivery=delivered` | A callback that records whether the broker accepted the message. |
| `flush(10)` | Waits up to 10 seconds for delivery. |
| `pending == 0 and not delivery_error` | Success: nothing is waiting, and there were no errors. |
| `time.sleep(min(2 ** (attempt - 1), 8))` | Waits longer after each failed attempt, up to 8 seconds. |
| `_publish_dlq(...)` | After 3 attempts, sends the message to `ais.dlq`. |
| `raise KafkaSinkError` | Fails the batch, so Spark does not record it as finished. |

| Failure | What happens |
|---|---|
| Spark stops | Messages wait in Kafka. Spark resumes from its checkpoint. |
| Producer stops | Live data is missed while it is down. Stored messages are safe. |
| Broker stops, data volume kept | Producers and consumers fail until it returns. Stored data survives. |
| Broker's volume is lost | Data is lost, because there is only one copy. |
| A message cannot be published | It is retried, then sent to `ais.dlq`. |
| Invalid message | It goes to `ais.invalid`, and the stream continues. |
| Duplicate event in the database | `ON CONFLICT (event_id) DO NOTHING` ignores it. |

### Delivery guarantee

From Kafka onward, this pipeline is **at-least-once**. Messages stored in Kafka are not skipped, but after a failure a batch can run again. Duplicates in PostgreSQL's event tables are prevented by `event_id`. Duplicates can still appear on the output Kafka topics and in the `anomaly` table, which has no unique key on the event.

### Why the live system does not use Kafka

The live `ingest` service does the same job with fewer moving parts: it validates messages and writes them directly to TimescaleDB in batches every second. On one laptop, a broker adds memory use and operational work without a real benefit. Kafka becomes useful with many consumers, multiple machines or a need to replay data.

---

## Differences between your report and the code

Your report's Chapter 4 describes the planned design. Some details differ from the code, so check these before a viva.

| Report says | Code does |
|---|---|
| Two topics, `ais_raw` and `ais_alerts` (Table 6) | **9 topics**, using dots (`ais.raw`). Anomalies go to `ais.anomaly`. `ais.alert` exists but is unused. |
| Partitions 0–3 (Table 6), which is 4 partitions | **3 partitions** (0, 1, 2) |
| Consumer group `ais-processing-group` with several consumers | **That group does not exist in the code.** Spark reads the partitions itself. The only named group for processing is `agent-investigation`. |
| Offsets stored in Kafka for recovery | True for the investigation consumer. **Spark uses its checkpoint folder instead.** |
| Replication for fault tolerance | **Replication factor 1**, so there is no broker fault tolerance. |
| Five-minute sliding windows in Spark | `WindowCalculator(window_minutes=60)` calculates tumbling windows, and `process_event_batch` ignores the result. Nothing is written to `window_metric` by this job. |
| Kafka and Spark run the live system | The live system uses the `ingest` service. |

`PRESENTATION_GUIDE.md` also says Compose has no Kafka volume. That is out of date: the `kafka-data` volume now exists.

## Known limitations

These are worth knowing if you are asked what you would improve.

1. **Watermark and de-duplication have limited effect.** `withWatermark` and `dropDuplicates` run inside `foreachBatch`, where each batch is an ordinary DataFrame. De-duplication therefore applies within one batch only. The database's `ON CONFLICT` handles repeats across batches.
2. **Spark's `vessel_latest` insert leaves `lat` and `lon` empty.** It fills `geom`, but not those two newer columns.
3. **Spark's anomalies are separate from the live ones.** They go to the `anomaly` table, and the React Anomalies page reads the `anomalies` table.
4. **Vessel state is in memory.** `vessel_states` in `AISProcessor` is a Python dictionary and is lost when Spark restarts.
5. **The live producer's delivery is not confirmed.** It has no delivery callback, so a failed send is not reported, and messages still buffered during a crash are lost.
6. **The investigation consumer can block the API.** `poll(timeout=1.0)` is a blocking call inside an `async` loop.
7. **Most output topics have no consumer in production code.** Only the test reads them.
8. **Kafka has no encryption or login locally.** The code supports `SASL_SSL`, but Compose uses `PLAINTEXT`. This is acceptable only because the port is bound to `127.0.0.1`.
9. **The Kafka path has limited test coverage.** The full end-to-end test runs only with `AQUATRACE_E2E=1`, and the local environment does not have `pyspark` installed.

## File map

| File | What it holds |
|---|---|
| `docker-compose.yml` | Kafka, Spark and producer services, and volumes |
| `Dockerfile.spark` | Spark image with Java and PySpark |
| `src/ship_analytics/kafka.py` | Topic list and topic creation |
| `src/ship_analytics/config.py` | `SHIP_*` settings, security checks |
| `src/ship_analytics/schemas.py` | `AisEvent` message format |
| `src/ship_analytics/metrics.py` | In-memory counters |
| `src/ship_analytics/logging.py` | Logging setup |
| `services/producer/aisstream.py` | Live AIS producer |
| `services/producer/replay.py` | JSONL replay producer |
| `services/producer/csv_replay.py` | Danish CSV producer |
| `services/stream_processor/job.py` | Spark consumer and output producer |
| `services/kafka_integration.py` | Investigation consumer and producer |
| `services/api/main.py` | `/kafka/offsets` and `/metrics` endpoints |
| `services/api/agent_router.py` | `/api/v1/agent/kafka/*` endpoints |
| `tests/test_e2e_six_events.py` | End-to-end Kafka test |
