"""Receiver against a local fake AIS feed server: subscribe, drop, idle, outage."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from websockets.asyncio.server import ServerConnection, serve

from ingest.aisstream_client import AISStreamReceiver, QueueItem
from ingest.metrics import IngestionMetrics

from .conftest import make_position_msg


class FakeAISStream:
    """Each connection runs the next scripted behaviour."""

    def __init__(self, script: list[str]) -> None:
        self.script = script
        self.subscriptions: list[dict[str, Any]] = []
        self.connections = 0
        self.user_agents: list[str | None] = []

    async def handler(self, ws: ServerConnection) -> None:
        sub = json.loads(await asyncio.wait_for(ws.recv(), timeout=3))
        self.subscriptions.append(sub)
        self.user_agents.append(ws.request.headers.get("User-Agent") if ws.request else None)
        behaviour = self.script[min(self.connections, len(self.script) - 1)]
        self.connections += 1
        if behaviour == "error":
            await ws.send(json.dumps({"error": "Api Key Is Not Valid"}))
            return
        for i in range(5):
            await ws.send(json.dumps(make_position_msg(mmsi=232000000 + self.connections * 10 + i)))
        if behaviour == "drop":
            return  # server closes -> client must reconnect
        if behaviour == "idle":
            await asyncio.sleep(10)
        if behaviour == "stream":
            await asyncio.sleep(10)


async def _run_receiver(port: int, metrics: IngestionMetrics, queue: asyncio.Queue[QueueItem],
                        seconds: float, idle: float = 5.0) -> AISStreamReceiver:
    receiver = AISStreamReceiver(
        f"ws://127.0.0.1:{port}", "test-key", [[[1.0, 2.0], [3.0, 4.0]]], queue, metrics,
        idle_timeout_s=idle, backoff_initial_s=0.05, backoff_max_s=0.2,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(receiver.run(stop))
    await asyncio.sleep(seconds)
    stop.set()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return receiver


@pytest.mark.asyncio
async def test_subscribes_and_reconnects_after_drop() -> None:
    fake = FakeAISStream(["drop", "drop", "stream"])
    metrics, queue = IngestionMetrics(), asyncio.Queue[QueueItem](maxsize=100)
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        await _run_receiver(port, metrics, queue, 1.5)
    assert fake.connections == 3
    assert metrics.reconnects >= 2
    assert queue.qsize() == 15  # every frame from every connection arrived
    sub = fake.subscriptions[0]
    assert sub["APIKey"] == "test-key"
    assert sub["BoundingBoxes"] == [[[1.0, 2.0], [3.0, 4.0]]]
    assert "ShipStaticData" in sub["FilterMessageTypes"]
    assert "PositionReport" in sub["FilterMessageTypes"]
    assert fake.user_agents[0] == "ais-client/1.0"  # the feed refuses unnamed clients


@pytest.mark.asyncio
async def test_idle_timeout_triggers_reconnect() -> None:
    fake = FakeAISStream(["idle", "stream"])
    metrics, queue = IngestionMetrics(), asyncio.Queue[QueueItem](maxsize=100)
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        await _run_receiver(port, metrics, queue, 1.2, idle=0.3)
    assert fake.connections >= 2
    assert metrics.last_error is not None and "IdleTimeout" in metrics.last_error


@pytest.mark.asyncio
async def test_upstream_error_backs_off() -> None:
    fake = FakeAISStream(["error"])
    metrics, queue = IngestionMetrics(), asyncio.Queue[QueueItem](maxsize=100)
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        await _run_receiver(port, metrics, queue, 1.0)
    assert queue.qsize() == 0
    assert metrics.last_error and "Api Key Is Not Valid" in metrics.last_error
    # backoff caps at 0.2 s, so roughly <= 1 / 0.1 attempts; mainly: it did not spin.
    assert 2 <= fake.connections <= 25


@pytest.mark.asyncio
async def test_outage_then_recovery() -> None:
    """Server goes away entirely (network down), comes back on the same port."""
    fake = FakeAISStream(["stream"])
    metrics, queue = IngestionMetrics(), asyncio.Queue[QueueItem](maxsize=100)
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
    receiver = AISStreamReceiver(
        f"ws://127.0.0.1:{port}", "k", [[[1.0, 2.0], [3.0, 4.0]]], queue, metrics,
        idle_timeout_s=5, backoff_initial_s=0.05, backoff_max_s=0.2,
    )
    stop = asyncio.Event()
    task = asyncio.create_task(receiver.run(stop))
    # Outage: connection refused (Windows takes ~2 s per refused connect).
    for _ in range(100):
        if metrics.reconnects >= 1:
            break
        await asyncio.sleep(0.1)
    assert metrics.reconnects >= 1 and queue.qsize() == 0
    async with serve(fake.handler, "127.0.0.1", port):
        for _ in range(100):
            if queue.qsize() == 5:
                break
            await asyncio.sleep(0.1)
    stop.set()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert queue.qsize() == 5


@pytest.mark.asyncio
async def test_full_queue_drops_and_counts() -> None:
    fake = FakeAISStream(["stream"])
    metrics, queue = IngestionMetrics(), asyncio.Queue[QueueItem](maxsize=2)
    async with serve(fake.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        await _run_receiver(port, metrics, queue, 0.5)
    assert queue.qsize() == 2
    assert metrics.dropped_queue_full == 3
