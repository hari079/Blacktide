"""Open Waters AIS -> Kafka ``ais.raw``.

Frames are published untouched, keyed by MMSI, so every report from one vessel stays in order and
the whole pipeline can be replayed. Validation and storage happen in ``ingest.consumer``.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any

from confluent_kafka import KafkaError, Producer

from ingest.aisstream_client import AISStreamReceiver, QueueItem
from ingest.config import IngestSettings
from ingest.metrics import IngestionMetrics
from ingest.regions import box_area, load_regions, subscription_boxes
from ingest.writer import BatchWriter
from ship_analytics.kafka import HEADER_RECEIVED_AT, TOPIC_RAW, KafkaSettings, ensure_topics
from ship_analytics.logging import get_logger

logger = get_logger("ingest.producer")

PUBLISHED = "kafka_ais_raw"


def frame_key(frame: str | bytes) -> tuple[bytes | None, str | None]:
    """Return the Kafka key (MMSI) and message type. Unparseable frames get no key."""
    try:
        msg: Any = json.loads(frame)
    except (ValueError, TypeError):
        return None, None
    if not isinstance(msg, dict):
        return None, None
    msg_type = msg.get("MessageType") if isinstance(msg.get("MessageType"), str) else None
    meta = msg.get("MetaData")
    mmsi = meta.get("MMSI") if isinstance(meta, dict) else None
    if mmsi is None and isinstance(msg_type, str):
        wrapper = msg.get("Message")
        body = wrapper.get(msg_type) if isinstance(wrapper, dict) else None
        mmsi = body.get("UserID") if isinstance(body, dict) else None
    return (str(mmsi).encode() if mmsi is not None else None), msg_type


class FramePublisher:
    """Publishes frames; waits for buffer space instead of dropping when the broker is slow."""

    def __init__(self, producer: Any, metrics: IngestionMetrics, topic: str = TOPIC_RAW) -> None:
        self.producer = producer
        self.metrics = metrics
        self.topic = topic

    def _delivered(self, error: KafkaError | None, _message: Any) -> None:
        if error is None:
            self.metrics.rows_written[PUBLISHED] += 1
        else:
            self.metrics.write_failures += 1
            self.metrics.last_error = str(error)[:200]
            logger.warning("kafka delivery failed: %s", error)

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

    async def run(self, queue: asyncio.Queue[QueueItem]) -> None:
        while True:
            received_at, frame = await queue.get()
            try:
                await self.publish(received_at, frame)
            except Exception:  # one bad frame must never stop the stream
                logger.exception("failed to publish frame")
            finally:
                queue.task_done()
                self.metrics.queue_depth = queue.qsize()


async def run_producer(settings: IngestSettings, kafka: KafkaSettings, stop: asyncio.Event) -> IngestionMetrics:
    if settings.data_mode != "live":
        raise RuntimeError("live AIS ingestion only runs with DATA_MODE=live")
    if settings.openwaters_token is None or not settings.openwaters_token.get_secret_value():
        raise RuntimeError("SHIP_OPENWATERS_TOKEN is not set: create a token at openwaters.io/account/ais/tokens")

    await asyncio.to_thread(ensure_topics, kafka)
    regions = load_regions(settings.regions_file, settings.allow_global)
    region_ids = [r.id for r in regions]
    metrics = IngestionMetrics()
    metrics.queue_max = settings.queue_max
    queue: asyncio.Queue[QueueItem] = asyncio.Queue(maxsize=settings.queue_max)
    producer = Producer(kafka.producer_config("ais-producer"))
    publisher = FramePublisher(producer, metrics)
    status = BatchWriter(settings.database_url, metrics)  # used only for the health snapshot
    boxes = subscription_boxes(regions)
    receiver = AISStreamReceiver(
        settings.ais_url, settings.openwaters_token.get_secret_value(), boxes, queue, metrics,
        user_agent=settings.ais_user_agent,
        idle_timeout_s=settings.idle_timeout_s, backoff_initial_s=settings.backoff_initial_s,
        backoff_max_s=settings.backoff_max_s,
    )
    logger.info("producing to %s regions=%s area=%.0f sq deg", TOPIC_RAW, region_ids, box_area(boxes))

    async def status_loop() -> None:
        while not stop.is_set():
            metrics.queue_depth = queue.qsize()
            await status.write_status(f"{settings.instance}-producer", region_ids, "aisstream")
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.status_interval_s)
            except TimeoutError:
                pass

    tasks = [
        asyncio.create_task(receiver.run(stop), name="receiver"),
        asyncio.create_task(publisher.run(queue), name="publisher"),
        asyncio.create_task(status_loop(), name="status"),
    ]
    await stop.wait()
    logger.info("shutting down: flushing %d queued frames", queue.qsize())
    tasks[0].cancel()
    try:
        await asyncio.wait_for(queue.join(), timeout=15)
    except TimeoutError:
        logger.warning("drain timed out with %d frames left", queue.qsize())
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await asyncio.to_thread(producer.flush, 15)
    metrics.connected = False
    await status.write_status(f"{settings.instance}-producer", region_ids, "aisstream")
    await status.close()
    return metrics
