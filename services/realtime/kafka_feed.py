"""Bridge from Kafka ``ais.clean`` to the EventBus: the low-latency path for live positions.

Each API process reads the stream with its own consumer group and never commits offsets: a browser
only needs what is happening now, and a reconnecting client gets a snapshot from the database.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
from collections import deque
from datetime import UTC, datetime
from typing import Any

import psycopg
from confluent_kafka import Consumer, KafkaError
from psycopg.rows import dict_row

from services.realtime.bus import TOPIC_POSITIONS, TOPIC_ZONE, EventBus
from services.realtime.feed import ZoneTracker
from ship_analytics.kafka import TOPIC_CLEAN, KafkaSettings
from ship_analytics.logging import get_logger

logger = get_logger("realtime.kafka_feed")

VESSELS_SQL = "SELECT mmsi, name, vessel_class FROM vessels WHERE name IS NOT NULL OR vessel_class IS NOT NULL"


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


latency = LatencyTracker()


def _r1(x: float | None) -> float | None:
    return None if x is None else round(float(x), 1)


def to_update(event: dict[str, Any], names: dict[int, dict[str, Any]]) -> dict[str, Any]:
    """Turn an ``ais.clean`` event into the WebSocket position shape."""
    known = names.get(event["mmsi"], {})
    return {
        "mmsi": event["mmsi"], "lat": event["lat"], "lon": event["lon"], "sog": _r1(event.get("sog")),
        "cog": _r1(event.get("cog")), "heading": event.get("heading"), "nav_status": event.get("nav_status"),
        "event_time": event["event_time"], "received_at": event.get("received_at"),
        "vessel_class": event.get("vessel_class") or known.get("vessel_class"), "name": known.get("name"),
        "suspect_jump": bool(event.get("suspect_jump")),
    }


class KafkaPositionFeed:
    def __init__(self, kafka: KafkaSettings, dsn: str, bus: EventBus, zones: ZoneTracker, *,
                 tracker: LatencyTracker = latency, names_every_s: float = 30.0) -> None:
        self.kafka = kafka
        self.dsn = dsn
        self.bus = bus
        self.zones = zones
        self.tracker = tracker
        self.names_every_s = names_every_s
        self.names: dict[int, dict[str, Any]] = {}
        self._last_event: dict[int, str] = {}

    async def _refresh_names(self) -> None:
        try:
            async with await psycopg.AsyncConnection.connect(self.dsn, autocommit=True, row_factory=dict_row) as conn:
                rows = await (await conn.execute(VESSELS_SQL)).fetchall()
            self.names = {r["mmsi"]: r for r in rows}
        except psycopg.Error as exc:
            logger.warning("could not refresh vessel names: %s", exc)

    async def handle(self, values: list[bytes]) -> int:
        """Publish one batch. Returns the number of updates sent."""
        updates = []
        now = datetime.now(UTC)
        for value in values:
            try:
                event = json.loads(value)
                mmsi, event_time = event["mmsi"], event["event_time"]
            except (ValueError, KeyError, TypeError):
                logger.warning("skipping malformed ais.clean event")
                continue
            last = self._last_event.get(mmsi)
            if last is not None and datetime.fromisoformat(event_time) <= datetime.fromisoformat(last):
                continue
            self._last_event[mmsi] = event_time
            updates.append(to_update(event, self.names))
            if event.get("received_at"):
                self.tracker.record((now - datetime.fromisoformat(event["received_at"])).total_seconds() * 1000)
        if updates:
            await self.bus.publish(TOPIC_POSITIONS, {"updates": updates, "ts": now.isoformat()})
            for update in updates:
                for zone_event in self.zones.update(update):
                    await self.bus.publish(TOPIC_ZONE, zone_event)
        return len(updates)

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
