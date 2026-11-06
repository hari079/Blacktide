"""Producer and writer behaviour against fake Kafka clients."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from ingest.aisstream_client import Processor
from ingest.consumer import Outbox, WriterLoop, clean_event, received_at_of
from ingest.metrics import IngestionMetrics
from ingest.models import PositionFix, Reject
from ingest.producer import FramePublisher, frame_key
from ingest.regions import Region
from ingest.validate import Validator
from ship_analytics.kafka import (
    HEADER_RECEIVED_AT,
    TOPIC_CLEAN,
    TOPIC_DLQ,
    TOPIC_INVALID,
    TOPIC_RAW,
    TOPICS,
    KafkaSettings,
)

from .conftest import make_position_msg

NOW = datetime(2026, 11, 4, 18, 6, tzinfo=UTC)


class FakeProducer:
    def __init__(self, fail_times: int = 0) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail_times = fail_times
        self.polls = 0

    def produce(self, topic: str, key: Any = None, value: Any = None, headers: Any = None, on_delivery: Any = None) -> None:
        if self.fail_times:
            self.fail_times -= 1
            raise BufferError("queue full")
        self.sent.append({"topic": topic, "key": key, "value": value, "headers": headers})
        if on_delivery:
            on_delivery(None, None)

    def poll(self, _timeout: float = 0) -> int:
        self.polls += 1
        return 0


class FakeMessage:
    def __init__(self, value: bytes, *, headers: list[tuple[str, bytes]] | None = None, key: bytes | None = b"1") -> None:
        self._value = value
        self._headers = headers
        self._key = key

    def error(self) -> None:
        return None

    def value(self) -> bytes:
        return self._value

    def key(self) -> bytes | None:
        return self._key

    def headers(self) -> list[tuple[str, bytes]] | None:
        return self._headers

    def timestamp(self) -> tuple[int, int]:
        return 1, int(NOW.timestamp() * 1000)

    def topic(self) -> str:
        return TOPIC_RAW

    def partition(self) -> int:
        return 0

    def offset(self) -> int:
        return 7


class FakeConsumer:
    def __init__(self) -> None:
        self.commits = 0

    def commit(self, asynchronous: bool = True) -> None:
        self.commits += 1


class FakeWriter:
    """Records call order so tests can prove the database write happens before publish and commit."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.records: list[Any] = []

    async def put(self, record: Any) -> None:
        self.records.append(record)

    async def flush(self) -> None:
        self.events.append("flush")


def make_loop(producer: FakeProducer | None = None) -> tuple[WriterLoop, FakeWriter, FakeProducer, FakeConsumer, list[str]]:
    events: list[str] = []
    metrics = IngestionMetrics()
    validator = Validator(metrics)
    writer = FakeWriter(events)
    outbox = Outbox(validator)
    regions = [Region(id="english_channel", name="Channel", boxes=[[[48.5, -6.0], [51.6, 2.6]]])]
    processor = Processor(validator, writer, metrics, regions, emit=outbox.collect)  # type: ignore[arg-type]
    fake_producer = producer or FakeProducer()
    consumer = FakeConsumer()
    loop = WriterLoop(consumer, fake_producer, processor, writer, outbox, metrics)  # type: ignore[arg-type]
    return loop, writer, fake_producer, consumer, events


def frame(**kwargs: Any) -> bytes:
    from datetime import timedelta

    moment = (datetime.now(UTC) - timedelta(seconds=30)).strftime("%Y-%m-%d %H:%M:%S.000000000 +0000 UTC")
    return json.dumps(make_position_msg(time_utc=moment, **kwargs)).encode()


def test_frame_key_uses_mmsi() -> None:
    key, msg_type = frame_key(frame(mmsi=232013572))
    assert key == b"232013572"
    assert msg_type == "PositionReport"


def test_frame_key_handles_garbage() -> None:
    assert frame_key(b"not json") == (None, None)
    assert frame_key(b"[1, 2]") == (None, None)


@pytest.mark.asyncio
async def test_publisher_keeps_frame_and_stamps_received_at() -> None:
    producer = FakeProducer()
    metrics = IngestionMetrics()
    raw = frame(mmsi=232013572)
    await FramePublisher(producer, metrics).publish(NOW, raw.decode())
    sent = producer.sent[0]
    assert sent["topic"] == TOPIC_RAW
    assert sent["key"] == b"232013572"
    assert sent["value"] == raw
    assert sent["headers"] == [(HEADER_RECEIVED_AT, NOW.isoformat().encode())]
    assert metrics.rows_written["kafka_ais_raw"] == 1


@pytest.mark.asyncio
async def test_publisher_waits_when_the_local_queue_is_full() -> None:
    producer = FakeProducer(fail_times=2)
    await FramePublisher(producer, IngestionMetrics()).publish(NOW, frame())
    assert len(producer.sent) == 1
    assert producer.polls >= 2


def test_received_at_prefers_header_then_kafka_timestamp() -> None:
    other = datetime(2026, 1, 1, tzinfo=UTC)
    with_header = FakeMessage(b"{}", headers=[(HEADER_RECEIVED_AT, other.isoformat().encode())])
    assert received_at_of(with_header) == other
    assert received_at_of(FakeMessage(b"{}")) == NOW


@pytest.mark.asyncio
async def test_batch_is_stored_before_it_is_published_and_committed() -> None:
    loop, writer, producer, consumer, events = make_loop()
    original_commit = consumer.commit

    def commit(asynchronous: bool = True) -> None:
        events.append("commit")
        original_commit(asynchronous)

    consumer.commit = commit  # type: ignore[method-assign]
    await loop.process([FakeMessage(frame(mmsi=232013572))])
    assert len(writer.records) == 1
    assert events == ["flush", "commit"]
    clean = [m for m in producer.sent if m["topic"] == TOPIC_CLEAN]
    assert len(clean) == 1
    event = json.loads(clean[0]["value"])
    assert event["mmsi"] == 232013572
    assert event["region"] == "english_channel"
    assert event["received_at"]


@pytest.mark.asyncio
async def test_rejected_position_goes_to_invalid_not_clean() -> None:
    loop, _, producer, _, _ = make_loop()
    await loop.process([FakeMessage(frame(lat=95.0))])
    topics = [m["topic"] for m in producer.sent]
    assert TOPIC_CLEAN not in topics
    assert TOPIC_INVALID in topics


@pytest.mark.asyncio
async def test_poison_frame_is_dead_lettered_and_stream_continues() -> None:
    loop, _, producer, consumer, _ = make_loop()

    async def boom(*_: Any) -> None:
        raise RuntimeError("bad frame")

    good = loop.processor.handle
    calls = {"n": 0}

    async def first_fails(received_at: datetime, value: bytes) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            await boom()
        await good(received_at, value)

    loop.processor.handle = first_fails  # type: ignore[method-assign]
    await loop.process([FakeMessage(b"{}"), FakeMessage(frame(mmsi=232013572))])
    topics = [m["topic"] for m in producer.sent]
    assert TOPIC_DLQ in topics
    assert TOPIC_CLEAN in topics
    assert consumer.commits == 1
    letter = json.loads(next(m for m in producer.sent if m["topic"] == TOPIC_DLQ)["value"])
    assert letter["offset"] == 7
    assert "bad frame" in letter["error"]


def test_clean_event_contract() -> None:
    fix = PositionFix(mmsi=232013572, event_time=NOW, received_at=NOW, lat=50.1234567, lon=-1.5, msg_type="PositionReport",
                      sog=12.0, cog=90.0, heading=91.0, nav_status=0, region="english_channel")
    event = clean_event(fix, "cargo")
    assert event["lat"] == 50.123457
    assert event["heading"] == 91
    assert event["vessel_class"] == "cargo"


def test_late_positions_do_not_reach_live_consumers() -> None:
    outbox = Outbox(Validator(IngestionMetrics()))
    late = PositionFix(mmsi=232013572, event_time=NOW, received_at=NOW, lat=50.0, lon=-1.0, msg_type="PositionReport", is_late=True)
    outbox.collect(late)
    outbox.collect(Reject("duplicate", "PositionReport", NOW, mmsi=232013572))
    assert outbox.clean == []
    assert len(outbox.invalid) == 1


def test_topics_are_keyed_for_parallelism_with_retention() -> None:
    names = {t.name: t for t in TOPICS}
    assert names[TOPIC_RAW].partitions == 6
    assert names[TOPIC_CLEAN].partitions == 6
    assert all(int(t.config["retention.ms"]) > 0 for t in TOPICS)


def test_producer_config_is_idempotent_and_low_latency() -> None:
    config = KafkaSettings(brokers="b:9092").producer_config("x")
    assert config["enable.idempotence"] is True
    assert config["acks"] == "all"
    assert config["linger.ms"] <= 10


def test_consumer_commits_manually() -> None:
    config = KafkaSettings(brokers="b:9092").consumer_config("x", "group")
    assert config["enable.auto.commit"] is False
    assert config["group.id"] == "group"


def test_sasl_requires_credentials() -> None:
    with pytest.raises(ValueError, match="SASL"):
        KafkaSettings(brokers="b:9092", security_protocol="SASL_SSL").client_config("x")
    options = KafkaSettings(brokers="b:9092", security_protocol="SASL_SSL", sasl_mechanism="SCRAM-SHA-512",
                            sasl_username="u", sasl_password="p").spark_options()
    assert options["kafka.sasl.mechanism"] == "SCRAM-SHA-512"
