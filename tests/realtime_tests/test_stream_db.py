"""Change feed + WebSocket endpoint against a real database (INGEST_TEST_DATABASE_URL)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg.rows import dict_row
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from services.realtime.bus import TOPIC_ANOMALY, TOPIC_POSITIONS, TOPIC_ZONE, InProcessEventBus
from services.realtime.feed import DbChangeFeed, ZoneTracker

DSN = os.environ.get("INGEST_TEST_DATABASE_URL")
ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")
SERVICE = "ws-service-token"
JWT = "ws-test-secret-" + "y" * 40


def _exec(sql: str, *args: Any) -> None:
    assert DSN
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(sql, args or None)


def _latest(mmsi: int, lat: float, lon: float, t: datetime, cls: str | None = "cargo") -> None:
    _exec("""INSERT INTO vessels (mmsi, vessel_class, first_seen, last_seen) VALUES (%s, %s, %s, %s)
             ON CONFLICT (mmsi) DO UPDATE SET vessel_class = EXCLUDED.vessel_class""", mmsi, cls, t, t)
    _exec("""INSERT INTO vessel_latest (mmsi, event_time, received_at, geom, lat, lon, sog_knots, cog_degrees,
                 nav_status, source, updated_at)
             VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326), %s, %s, 10, 90, 0, 'aisstream', now())
             ON CONFLICT (mmsi) DO UPDATE SET event_time = EXCLUDED.event_time, lat = EXCLUDED.lat,
                 lon = EXCLUDED.lon, geom = EXCLUDED.geom, updated_at = now()""",
          mmsi, t, t, lon, lat, lat, lon)


@pytest.fixture(scope="module")
def migrated() -> None:
    assert DSN
    subprocess.run([sys.executable, "-m", "alembic", "-x", f"url={DSN}", "upgrade", "head"],
                   cwd=ROOT, check=True, capture_output=True)


@pytest.fixture
def clean(migrated: None) -> None:
    _exec("TRUNCATE vessel_latest, vessels, anomalies, zones, ingestion_status CASCADE")


# -- feed ----------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_feed_publishes_new_positions_once(clean: None) -> None:
    assert DSN
    bus = InProcessEventBus()
    sub = bus.subscribe(TOPIC_POSITIONS, TOPIC_ZONE, TOPIC_ANOMALY)
    feed = DbChangeFeed(DSN, bus, overlap_s=10)
    now = datetime.now(UTC)
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=dict_row) as conn:
        await feed.poll_once(conn)  # sets the watermark
        _latest(232300001, 50.5, -1.0, now)
        assert await feed.poll_once(conn) == 1
        topic, ev = sub.queue.get_nowait()
        assert topic == TOPIC_POSITIONS and ev["updates"][0]["mmsi"] == 232300001
        assert ev["updates"][0]["vessel_class"] == "cargo"
        assert await feed.poll_once(conn) == 0  # overlap re-read is de-duplicated
        _latest(232300001, 50.6, -1.0, now + timedelta(seconds=5))
        assert await feed.poll_once(conn) == 1


@pytest.mark.asyncio
async def test_feed_survives_late_commit(clean: None) -> None:
    """A transaction stamped earlier but committed later is still picked up (overlap window)."""
    assert DSN
    bus = InProcessEventBus()
    sub = bus.subscribe(TOPIC_POSITIONS)
    feed = DbChangeFeed(DSN, bus, overlap_s=10)
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=dict_row) as conn:
        await feed.poll_once(conn)
        slow = psycopg.connect(DSN)  # open transaction: now() is fixed at its start
        slow.execute("SELECT now()")
        await asyncio.sleep(0.3)
        _latest(232300002, 50.5, -1.0, datetime.now(UTC))  # commits first, later stamp
        await feed.poll_once(conn)
        slow.execute("""INSERT INTO vessels (mmsi, first_seen, last_seen) VALUES (232300003, now(), now());
                        INSERT INTO vessel_latest (mmsi, event_time, geom, lat, lon, source, updated_at)
                        VALUES (232300003, now(), ST_SetSRID(ST_MakePoint(-1, 50.5), 4326), 50.5, -1,
                                'aisstream', now())""")
        slow.commit()
        slow.close()
        await feed.poll_once(conn)
    seen = set()
    while not sub.queue.empty():
        seen |= {x["mmsi"] for x in sub.queue.get_nowait()[1]["updates"]}
    assert seen == {232300002, 232300003}


@pytest.mark.asyncio
async def test_feed_zone_events_and_anomalies(clean: None) -> None:
    assert DSN
    _exec("""INSERT INTO zones (name, kind, geom, source) VALUES ('box', 'user',
             ST_Multi(ST_MakeEnvelope(-1.5, 50.0, -0.5, 51.0, 4326))::geography, 'user')""")
    bus = InProcessEventBus()
    sub = bus.subscribe(TOPIC_ZONE, TOPIC_ANOMALY)
    feed = DbChangeFeed(DSN, bus)
    now = datetime.now(UTC)
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=dict_row) as conn:
        await feed.poll_once(conn)
        _latest(232300004, 50.5, -2.0, now)  # first sighting outside: no event
        await feed.poll_once(conn)
        _latest(232300004, 50.5, -1.0, now + timedelta(seconds=10))  # entry
        await feed.poll_once(conn)
        _latest(232300004, 50.5, 0.0, now + timedelta(seconds=20))  # exit
        _exec("""INSERT INTO anomalies (mmsi, type, severity, window_start, window_end, evidence, method)
                 VALUES (232300004, 'test', 'low', now(), now(), '{"x": 1}', 'rule.test')""")
        await feed.poll_once(conn)
        await feed.poll_once(conn)  # anomaly must not be re-published
    events = []
    while not sub.queue.empty():
        events.append(sub.queue.get_nowait())
    zone = [e for t, e in events if t == TOPIC_ZONE]
    assert [z["type"] for z in zone] == ["entry", "exit"]
    assert zone[0]["before"]["lon"] == -2.0 and zone[0]["after"]["lon"] == -1.0
    assert [e["type"] for t, e in events if t == TOPIC_ANOMALY] == ["test"]


def test_zone_tracker_first_sighting_inside_is_silent() -> None:
    zt = ZoneTracker()
    zt.load([{"id": 1, "name": "z", "kind": "user", "geometry": {
        "type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]]}}])
    base = {"mmsi": 1, "sog": 1, "cog": 1}
    assert zt.update({**base, "lat": 0.5, "lon": 0.5, "event_time": "a"}) == []
    assert [e["type"] for e in zt.update({**base, "lat": 2, "lon": 2, "event_time": "b"})] == ["exit"]


# -- websocket -----------------------------------------------------------------------
@pytest.fixture
def client(clean: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    from services.api.v1 import stream
    from services.api.v1.config import get_api_settings
    from services.realtime import bus as bus_mod
    from services.realtime.session import StreamLimits

    assert DSN
    for k, v in {"DATABASE_URL": DSN, "AUTH_MODE": "enabled", "JWT_SECRET": JWT, "API_TOKEN": SERVICE,
                 "ENVIRONMENT": "test", "REALTIME_FEED": "false"}.items():
        monkeypatch.setenv(k, v)
    get_api_settings.cache_clear()
    bus_mod.reset_bus()
    monkeypatch.setattr(stream, "LIMITS", StreamLimits(min_update_interval_s=0.2, batch_interval_s=0.1,
                                                       heartbeat_s=0.5, idle_timeout_s=60, cluster_interval_s=0.2))
    now = datetime.now(UTC)
    _latest(232300010, 50.5, -1.0, now)
    _latest(232300011, 50.6, -1.1, now, cls="tanker")
    _latest(232300012, 10.0, 10.0, now)  # outside bbox
    from services.api.v1.app import create_app

    with TestClient(create_app(), backend_options={"loop_factory": asyncio.SelectorEventLoop}) as c:
        yield c
    get_api_settings.cache_clear()
    bus_mod.reset_bus()


def _recv_until(ws: Any, type_: str, timeout: float = 5.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        msg: dict[str, Any] = ws.receive_json()
        if msg["type"] == type_:
            return msg
    raise AssertionError(f"no {type_} within {timeout}s")


def _publish(c: TestClient, topic: str, ev: dict[str, Any]) -> None:
    from services.realtime.bus import get_bus

    assert c.portal is not None
    c.portal.call(get_bus().publish, topic, ev)


def _upd(mmsi: int, lat: float, lon: float, cls: str = "cargo") -> dict[str, Any]:
    return {"mmsi": mmsi, "lat": lat, "lon": lon, "sog": 9.0, "cog": 45.0, "heading": 45, "nav_status": 0,
            "event_time": datetime.now(UTC).isoformat(), "vessel_class": cls, "name": None, "suspect_jump": False}


SUB = {"type": "subscribe", "bbox": [[50.0, -2.0], [51.0, 0.0]], "zoom": 10}


def test_ws_rejects_bad_token(client: TestClient) -> None:
    with client.websocket_connect("/ws/v1/stream?token=nope") as ws, pytest.raises(WebSocketDisconnect) as exc:
        ws.receive_json()
    assert exc.value.code == 4401


def test_ws_first_message_must_be_auth(client: TestClient) -> None:
    with client.websocket_connect("/ws/v1/stream") as ws:
        ws.send_json(SUB)
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
    assert exc.value.code == 4401


def test_ws_snapshot_delta_removed_resync(client: TestClient) -> None:
    with client.websocket_connect("/ws/v1/stream") as ws:
        ws.send_json({"type": "auth", "token": SERVICE})
        hello = ws.receive_json()
        assert hello["type"] == "hello" and hello["protocol"] == "aquatrace.stream.v1" and hello["subject"] == "service"
        ws.send_json(SUB)
        snap = _recv_until(ws, "snapshot")
        assert snap["seq"] == 1 and snap["reason"] == "subscribe" and snap["mode"] == "vessels"
        assert {v["mmsi"] for v in snap["vessels"]} == {232300010, 232300011}

        _publish(client, TOPIC_POSITIONS, {"updates": [_upd(232300020, 50.2, -0.5)]})
        d = _recv_until(ws, "delta")
        assert d["seq"] == 2 and [x["mmsi"] for x in d["updates"]] == [232300020]

        _publish(client, TOPIC_POSITIONS, {"updates": [_upd(232300010, 60.0, 5.0)]})  # leaves bbox
        d = _recv_until(ws, "delta")
        assert d["removed"] == [232300010] and d["seq"] == 3

        ws.send_json({"type": "resync"})
        snap = _recv_until(ws, "snapshot")
        assert snap["reason"] == "resync" and snap["seq"] == 4

        ws.send_json({"type": "subscribe", "bbox": [[51, 0], [50, 1]]})
        err = _recv_until(ws, "error")
        assert err["code"] == "invalid_message"
        ws.send_json({"type": "ping"})
        assert _recv_until(ws, "pong")


def test_ws_query_token_filters_and_clusters(client: TestClient) -> None:
    with client.websocket_connect(f"/ws/v1/stream?token={SERVICE}") as ws:
        assert ws.receive_json()["type"] == "hello"
        ws.send_json({**SUB, "filters": {"class": ["tanker"]}})
        snap = _recv_until(ws, "snapshot")
        assert [v["mmsi"] for v in snap["vessels"]] == [232300011]
        ws.send_json({**SUB, "zoom": 3})
        snap = _recv_until(ws, "snapshot")
        assert snap["mode"] == "clusters" and sum(c["count"] for c in snap["clusters"]) == 2
        _publish(client, TOPIC_POSITIONS, {"updates": [_upd(232300030, 50.3, -0.3)]})
        d = _recv_until(ws, "delta")
        assert d["updates"] == [] and sum(c["count"] for c in d["clusters"]) == 3


def test_ws_anomaly_and_zone_messages(client: TestClient) -> None:
    with client.websocket_connect(f"/ws/v1/stream?token={SERVICE}") as ws:
        ws.receive_json()
        ws.send_json(SUB)
        _recv_until(ws, "snapshot")
        _publish(client, TOPIC_ANOMALY, {"id": 1, "mmsi": 232300010, "type": "gap", "severity": "low",
                                         "lat": 50.5, "lon": -1.0, "evidence": {"x": 1}})
        a = _recv_until(ws, "anomaly_created")
        assert a["anomaly"]["id"] == 1 and a["seq"] == 2
        assert _recv_until(ws, "delta")["anomalies"][0]["id"] == 1
        _publish(client, TOPIC_ZONE, {"zone_id": 1, "zone_name": "z", "zone_kind": "user", "mmsi": 232300010,
                                      "type": "entry", "t": "x", "before": {"lat": 49.0, "lon": -1.0},
                                      "after": {"lat": 50.5, "lon": -1.0}})
        z = _recv_until(ws, "zone_event")
        assert z["event"]["type"] == "entry"


def test_ws_overflow_triggers_snapshot(client: TestClient) -> None:
    with client.websocket_connect(f"/ws/v1/stream?token={SERVICE}") as ws:
        ws.receive_json()
        ws.send_json(SUB)
        _recv_until(ws, "snapshot")

        async def flood() -> None:
            from services.realtime.bus import get_bus

            for i in range(600):  # subscription queue holds 500
                await get_bus().publish(TOPIC_POSITIONS, {"updates": [_upd(232400000 + i, 50.5, -1.0)]})

        assert client.portal is not None
        client.portal.call(flood)
        snap = _recv_until(ws, "snapshot")
        assert snap["reason"] == "overflow"


def test_ws_heartbeat_ping(client: TestClient) -> None:
    with client.websocket_connect(f"/ws/v1/stream?token={SERVICE}") as ws:
        ws.receive_json()
        assert _recv_until(ws, "ping", timeout=3)["ts"]
