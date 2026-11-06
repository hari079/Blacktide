"""StreamState (pure) and InProcessEventBus."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from services.realtime.bus import InProcessEventBus
from services.realtime.protocol import SubscribeMsg, client_message_adapter
from services.realtime.session import StreamLimits, StreamState, cell_size_deg

NOW = datetime(2026, 11, 5, 12, 0, tzinfo=UTC)
BBOX = [[50.0, -2.0], [51.0, 0.0]]


def u(mmsi: int, lat: float = 50.5, lon: float = -1.0, cls: str | None = "cargo",
      age_s: float = 10) -> dict[str, Any]:
    return {"mmsi": mmsi, "lat": lat, "lon": lon, "sog": 10.0, "cog": 90.0, "heading": 90, "nav_status": 0,
            "event_time": (NOW - timedelta(seconds=age_s)).isoformat(), "vessel_class": cls, "name": None,
            "suspect_jump": False}


def sub(**kw: Any) -> SubscribeMsg:
    return SubscribeMsg.model_validate({"type": "subscribe", "bbox": BBOX, **kw})


def test_snapshot_then_coalesced_throttled_delta() -> None:
    s = StreamState()
    snap = s.snapshot(sub(), [u(1), u(2)], 100.0, NOW, "subscribe")
    assert snap["seq"] == 1 and snap["mode"] == "vessels" and snap["total"] == 2
    s.on_positions([u(1, lon=-0.9), u(1, lon=-0.8), u(3)])
    d = s.flush(100.2, NOW)  # vessel 1 was sent 0.2 s ago (snapshot): held; 3 is new: sent
    assert d and [x["mmsi"] for x in d["updates"]] == [3] and d["pending"] == 1 and d["seq"] == 2
    d = s.flush(102.0, NOW)
    assert d and d["updates"][0]["mmsi"] == 1 and d["updates"][0]["lon"] == -0.8  # coalesced to latest
    assert s.flush(103.0, NOW) is None  # nothing new -> no empty delta


def test_leaving_bbox_and_staleness_produce_removed() -> None:
    s = StreamState()
    s.snapshot(sub(), [u(1), u(2)], 0.0, NOW, "subscribe")
    s.on_positions([u(1, lat=52.0)])
    d = s.flush(5.0, NOW)
    assert d and d["removed"] == [1] and d["updates"] == []
    s.on_positions([u(1, lat=50.2)])  # comes back
    d = s.flush(10.0, NOW)
    assert d and [x["mmsi"] for x in d["updates"]] == [1]
    later = NOW + timedelta(minutes=31)  # default seen_within_minutes=30
    d = s.flush(20.0, later)
    assert d and d["removed"] == [1, 2]


def test_filters() -> None:
    s = StreamState()
    s.snapshot(sub(filters={"class": ["tanker"]}), [u(1, cls="cargo"), u(2, cls="tanker")], 0, NOW, "subscribe")
    assert set(s.state) == {2}
    s2 = StreamState()
    s2.snapshot(SubscribeMsg.model_validate({"type": "subscribe", "filters": {"mmsi": [7]}}),
                [u(7, lat=-30, lon=100), u(8)], 0, NOW, "subscribe")
    assert set(s2.state) == {7}  # no bbox: global, mmsi-filtered


def test_antimeridian_bbox() -> None:
    s = StreamState()
    s.snapshot(SubscribeMsg.model_validate({"type": "subscribe", "bbox": [[-10, 170], [10, -170]]}),
               [u(1, lat=0, lon=175), u(2, lat=0, lon=-175), u(3, lat=0, lon=0)], 0, NOW, "subscribe")
    assert set(s.state) == {1, 2}


def test_payload_cap_round_robin() -> None:
    s = StreamState(StreamLimits(max_updates_per_delta=2))
    s.snapshot(sub(), [], 0, NOW, "subscribe")
    s.on_positions([u(i) for i in range(1, 6)])
    sizes = []
    t = 10.0
    while (d := s.flush(t, NOW)) is not None:
        sizes.append(len(d["updates"]))
        t += 1
    assert sizes == [2, 2, 1]


def test_cluster_mode_when_zoomed_out() -> None:
    s = StreamState(StreamLimits(cluster_interval_s=5))
    snap = s.snapshot(sub(zoom=4), [u(1, lat=50.1, lon=-1.9), u(2, lat=50.2, lon=-1.8), u(3, lat=50.9, lon=-0.1)],
                      0, NOW, "subscribe")
    assert snap["mode"] == "clusters" and snap["vessels"] == []
    assert sum(c["count"] for c in snap["clusters"]) == 3
    s.on_positions([u(4)])
    assert s.flush(1.0, NOW) is None  # clusters refresh at most every 5 s
    d = s.flush(6.0, NOW)
    assert d and d["clusters"] and sum(c["count"] for c in d["clusters"]) == 4 and d["updates"] == []


def test_cluster_mode_when_too_many() -> None:
    s = StreamState(StreamLimits(max_vessels_before_clustering=2))
    assert s.snapshot(sub(zoom=12), [u(1), u(2), u(3)], 0, NOW, "subscribe")["mode"] == "clusters"


def test_anomalies_and_zone_events_scoped_to_subscription() -> None:
    s = StreamState()
    s.snapshot(sub(), [u(1)], 0, NOW, "subscribe")
    assert s.on_anomaly({"id": 9, "mmsi": 1, "type": "gap", "severity": "low", "lat": None, "lon": None})
    assert not s.on_anomaly({"id": 10, "mmsi": 99, "type": "gap", "severity": "low", "lat": 10.0, "lon": 10.0})
    d = s.flush(5, NOW)
    assert d and d["anomalies"] == [{"id": 9, "mmsi": 1, "type": "gap", "severity": "low"}]
    inside = {"mmsi": 5, "before": {"lat": 49.0, "lon": -1}, "after": {"lat": 50.5, "lon": -1}}
    outside = {"mmsi": 5, "before": {"lat": 10.0, "lon": 10}, "after": {"lat": 11.0, "lon": 10}}
    assert s.wants_zone_event(inside) and not s.wants_zone_event(outside)


def test_cell_size_shrinks_with_zoom() -> None:
    assert cell_size_deg(2) > cell_size_deg(6) > cell_size_deg(10) >= 0.05


def test_client_message_validation() -> None:
    m = client_message_adapter.validate_json('{"type":"subscribe","bbox":[[50,-2],[51,0]],"zoom":9}')
    assert isinstance(m, SubscribeMsg) and m.filters.seen_within_minutes == 30
    with pytest.raises(ValueError):
        client_message_adapter.validate_json('{"type":"subscribe","bbox":[[51,-2],[50,0]]}')
    with pytest.raises(ValueError):
        client_message_adapter.validate_json('{"type":"teleport"}')


@pytest.mark.asyncio
async def test_bus_fanout_and_overflow() -> None:
    bus = InProcessEventBus()
    a = bus.subscribe("t1", maxsize=2)
    b = bus.subscribe("t1", "t2", maxsize=10)
    for i in range(3):
        await bus.publish("t1", {"i": i})
    await bus.publish("t2", {"x": 1})
    assert a.take_overflow() and a.queue.qsize() == 0 and a.dropped == 3
    assert b.queue.qsize() == 4 and not b.take_overflow()
    assert await b.get() == ("t1", {"i": 0})
    assert await asyncio.wait_for(a.get(timeout=0.05), 1) is None
    a.close()
    assert bus.subscriber_count == 1
