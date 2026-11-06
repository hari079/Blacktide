"""Kafka ais.clean -> EventBus."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from services.realtime.bus import TOPIC_POSITIONS, InProcessEventBus
from services.realtime.feed import ZoneTracker
from services.realtime.kafka_feed import KafkaPositionFeed, LatencyTracker, to_update
from ship_analytics.kafka import KafkaSettings


def event(mmsi: int = 232013572, seconds_ago: float = 0.0, **extra: Any) -> dict[str, Any]:
    t = datetime.now(UTC) - timedelta(seconds=seconds_ago)
    return {"mmsi": mmsi, "event_time": t.isoformat(), "received_at": t.isoformat(), "lat": 50.0, "lon": -1.0,
            "sog": 12.04, "cog": 90.0, "heading": 91, "nav_status": 0, "suspect_jump": False,
            "region": "english_channel", "vessel_class": "cargo", **extra}


def make_feed() -> tuple[KafkaPositionFeed, InProcessEventBus, LatencyTracker]:
    bus = InProcessEventBus()
    tracker = LatencyTracker()
    feed = KafkaPositionFeed(KafkaSettings(brokers="b:9092"), "dsn", bus, ZoneTracker(), tracker=tracker)
    return feed, bus, tracker


@pytest.mark.asyncio
async def test_positions_reach_the_bus_with_latency_recorded() -> None:
    feed, bus, tracker = make_feed()
    sub = bus.subscribe(TOPIC_POSITIONS)
    sent = await feed.handle([json.dumps(event(seconds_ago=0.2)).encode()])
    assert sent == 1
    item = await sub.get(timeout=1)
    assert item is not None
    update = item[1]["updates"][0]
    assert update["mmsi"] == 232013572
    assert update["sog"] == 12.0
    assert update["received_at"]
    assert tracker.summary()["samples"] == 1
    assert tracker.summary()["p50_ms"] >= 200


@pytest.mark.asyncio
async def test_older_report_for_a_vessel_is_ignored() -> None:
    feed, _, _ = make_feed()
    assert await feed.handle([json.dumps(event(seconds_ago=1)).encode()]) == 1
    assert await feed.handle([json.dumps(event(seconds_ago=5)).encode()]) == 0


@pytest.mark.asyncio
async def test_malformed_event_does_not_stop_the_batch() -> None:
    feed, _, _ = make_feed()
    assert await feed.handle([b"not json", json.dumps({"mmsi": 1}).encode(), json.dumps(event()).encode()]) == 1


def test_update_uses_known_name_and_falls_back_for_class() -> None:
    names = {232013572: {"name": "EVER GIVEN", "vessel_class": "tanker"}}
    assert to_update(event(vessel_class=None), names)["vessel_class"] == "tanker"
    assert to_update(event(), names)["name"] == "EVER GIVEN"
    assert to_update(event(), {})["name"] is None


def test_latency_summary() -> None:
    tracker = LatencyTracker()
    assert tracker.summary()["p50_ms"] is None
    for ms in range(1, 101):
        tracker.record(float(ms))
    summary = tracker.summary()
    assert summary["samples"] == 100
    assert summary["p50_ms"] == 51.0
    assert summary["p95_ms"] == 96.0
    assert summary["max_ms"] == 100.0
