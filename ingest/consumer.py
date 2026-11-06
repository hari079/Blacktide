"""Kafka ``ais.raw`` -> validation -> TimescaleDB, then ``ais.clean`` for live consumers.

Each poll is one unit of work: validate, write to the database, publish, commit the offsets. A crash
replays at most one poll, and ``vessel_positions_dedup`` makes the replay harmless (at-least-once
delivery with idempotent storage). Consumers of ``ais.clean`` only see rows that are already stored.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import Any

from confluent_kafka import Consumer, KafkaError, Message, Producer

from ingest.aisstream_client import Processor
from ingest.config import IngestSettings
from ingest.metrics import IngestionMetrics
from ingest.models import PositionFix, Reject
from ingest.regions import load_regions
from ingest.validate import Validator
from ingest.writer import BatchWriter
from ship_analytics.kafka import (
    HEADER_RECEIVED_AT,
    TOPIC_CLEAN,
    TOPIC_DLQ,
    TOPIC_INVALID,
    TOPIC_RAW,
    KafkaSettings,
    ensure_topics,
)
from ship_analytics.logging import get_logger

logger = get_logger("ingest.consumer")

GROUP_ID = "ais-writer"


def received_at_of(message: Any) -> datetime:
    """Arrival time stamped by the producer; falls back to the Kafka timestamp."""
    for name, value in message.headers() or []:
        if name == HEADER_RECEIVED_AT:
            try:
                return datetime.fromisoformat(value.decode())
            except (ValueError, AttributeError):
                break
    _, millis = message.timestamp()
    return datetime.fromtimestamp(millis / 1000, UTC) if millis and millis > 0 else datetime.now(UTC)


def clean_event(fix: PositionFix, vessel_class: str | None) -> dict[str, Any]:
    """The ``ais.clean`` contract, read by the API feed and Spark."""
    assert fix.lat is not None and fix.lon is not None and fix.event_time is not None
    return {
        "mmsi": fix.mmsi, "event_time": fix.event_time.isoformat(), "received_at": fix.received_at.isoformat(),
        "lat": round(fix.lat, 6), "lon": round(fix.lon, 6), "sog": fix.sog, "cog": fix.cog,
        "heading": None if fix.heading is None else int(fix.heading), "nav_status": fix.nav_status,
        "suspect_jump": fix.suspect_jump, "region": fix.region, "vessel_class": vessel_class,
    }


class Outbox:
    """Events held until their batch is committed to the database."""

    def __init__(self, validator: Validator) -> None:
        self.validator = validator
        self.clean: list[tuple[bytes, str]] = []
        self.invalid: list[tuple[bytes | None, str]] = []

    def collect(self, record: Any) -> None:
        if isinstance(record, PositionFix) and not record.is_late:
            event = clean_event(record, self.validator.vessel_class(record.mmsi))
            self.clean.append((str(record.mmsi).encode(), json.dumps(event)))
        elif isinstance(record, Reject):
            key = str(record.mmsi).encode() if record.mmsi is not None else None
            self.invalid.append((key, json.dumps({
                "reason": record.reason, "msg_type": record.msg_type, "mmsi": record.mmsi,
                "received_at": record.received_at.isoformat(), "detail": record.detail,
            })))


class WriterLoop:
    def __init__(self, consumer: Any, producer: Any, processor: Processor, writer: BatchWriter,
                 outbox: Outbox, metrics: IngestionMetrics, *, batch: int = 1000, wait_s: float = 0.05) -> None:
        self.consumer = consumer
        self.producer = producer
        self.processor = processor
        self.writer = writer
        self.outbox = outbox
        self.metrics = metrics
        self.batch = batch
        self.wait_s = wait_s

    def _dead_letter(self, message: Message, error: Exception) -> None:
        self.producer.produce(TOPIC_DLQ, key=message.key(), value=json.dumps({
            "topic": message.topic(), "partition": message.partition(), "offset": message.offset(),
            "error": f"{type(error).__name__}: {error}"[:300],
            "value": (message.value() or b"").decode("utf-8", "replace")[:10_000],
        }))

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

    def publish(self) -> None:
        for key, value in self.outbox.clean:
            self._produce(TOPIC_CLEAN, key, value)
        for key_or_none, value in self.outbox.invalid:
            self._produce(TOPIC_INVALID, key_or_none, value)
        self.outbox.clean.clear()
        self.outbox.invalid.clear()
        self.producer.poll(0)

    def _produce(self, topic: str, key: bytes | None, value: str) -> None:
        while True:
            try:
                self.producer.produce(topic, key=key, value=value)
                return
            except BufferError:
                self.producer.poll(0.05)

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            messages = await asyncio.to_thread(self.consumer.consume, self.batch, self.wait_s)
            self.metrics.connected = True
            if messages:
                await self.process(messages)


async def run_writer(settings: IngestSettings, kafka: KafkaSettings, stop: asyncio.Event) -> IngestionMetrics:
    await asyncio.to_thread(ensure_topics, kafka)
    regions = load_regions(settings.regions_file, settings.allow_global)
    region_ids = [r.id for r in regions]
    metrics = IngestionMetrics()
    validator = Validator(
        metrics, max_future_s=settings.max_future_s, max_age_s=settings.max_age_s,
        jump_knots={"default": settings.jump_speed_knots}, dedup_cache_size=settings.dedup_cache_size,
    )
    writer = BatchWriter(settings.database_url, metrics, buffer_max=settings.writer_buffer_max)
    latest, classes = await writer.fetch_state()
    for mmsi, event_time, lat, lon in latest:
        validator.prime_last(mmsi, event_time, lat, lon)
    for mmsi, vessel_class in classes:
        validator.prime_class(mmsi, vessel_class)
    logger.info("consuming %s group=%s primed_vessels=%d", TOPIC_RAW, GROUP_ID, len(latest))

    outbox = Outbox(validator)
    processor = Processor(validator, writer, metrics, regions, emit=outbox.collect)
    consumer = Consumer(kafka.consumer_config("ais-writer", GROUP_ID))
    consumer.subscribe([TOPIC_RAW])
    producer = Producer(kafka.producer_config("ais-writer"))
    loop = WriterLoop(consumer, producer, processor, writer, outbox, metrics)

    async def status_loop() -> None:
        while not stop.is_set():
            await writer.write_status(settings.instance, region_ids, "aisstream")
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.status_interval_s)
            except TimeoutError:
                pass

    status = asyncio.create_task(status_loop(), name="status")
    try:
        await loop.run(stop)
    finally:
        status.cancel()
        await asyncio.gather(status, return_exceptions=True)
        await asyncio.to_thread(producer.flush, 15)
        await asyncio.to_thread(consumer.close)
        metrics.connected = False
        await writer.write_status(settings.instance, region_ids, "aisstream")
        await writer.close()
    return metrics
