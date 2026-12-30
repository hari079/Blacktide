"""Live AIS receiver and frame processing, plus the ``python -m ingest`` entry point.

The feed is Open Waters AIS, whose ``/v0/stream`` uses aisstream.io's message format.

* The receiver only reads frames and ``put_nowait``s them; it never awaits Kafka or the DB.
  A full queue drops the frame and increments ``dropped_queue_full``.
* Reconnect with exponential backoff and full jitter; an idle stream (no frames
  for ``idle_timeout_s``) is treated as a dead connection.
* The subscription message (which contains the API key) is never logged.

Run ``python -m ingest producer`` and ``python -m ingest writer`` (see ``ingest/__main__.py``).
"""

from __future__ import annotations

import asyncio
import json
import random
import signal
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from websockets.asyncio.client import connect

from ingest.config import IngestSettings
from ingest.decode import SUBSCRIBED_TYPES, decode_message
from ingest.metrics import IngestionMetrics
from ingest.models import PositionFix, Reject, StaticReport
from ingest.regions import Region, region_of
from ingest.validate import Validator
from ingest.writer import BatchWriter
from ship_analytics.logging import configure_logging, get_logger

logger = get_logger("ingest.aisstream")

QueueItem = tuple[datetime, str | bytes]


class IdleTimeout(Exception):
    pass


class UpstreamError(Exception):
    pass


def backoff_delay(attempt: int, initial: float, maximum: float, rng: Callable[[float, float], float] = random.uniform) -> float:
    """Full-jitter exponential backoff (AWS style)."""
    cap = min(maximum, initial * (2 ** min(attempt, 16)))
    return rng(initial / 2, cap)


class AISStreamReceiver:
    def __init__(
        self,
        url: str,
        api_key: str,
        boxes: list[list[list[float]]],
        queue: asyncio.Queue[QueueItem],
        metrics: IngestionMetrics,
        *,
        idle_timeout_s: float = 60.0,
        backoff_initial_s: float = 1.0,
        backoff_max_s: float = 60.0,
        message_types: list[str] | None = None,
        user_agent: str = "ais-client/1.0",
    ) -> None:
        self.url = url
        self.user_agent = user_agent
        self._subscription = json.dumps({
            "APIKey": api_key,
            "BoundingBoxes": boxes,
            "FilterMessageTypes": message_types or SUBSCRIBED_TYPES,
        })
        self.queue = queue
        self.metrics = metrics
        self.idle_timeout_s = idle_timeout_s
        self.backoff_initial_s = backoff_initial_s
        self.backoff_max_s = backoff_max_s
        self.connections = 0
        self.session_frames = 0

    async def _session(self) -> int:
        """One connection lifetime. Returns frames received; raises on failure."""
        self.session_frames = 0
        async with connect(self.url, max_size=2**22, open_timeout=20, ping_interval=20,
                           ping_timeout=20, close_timeout=5, user_agent_header=self.user_agent) as ws:
            # The feed closes connections that do not subscribe within ~3 s.
            await ws.send(self._subscription)
            self.connections += 1
            self.metrics.connected = True
            logger.info("connected to the AIS feed (connection #%d)", self.connections)
            while True:
                try:
                    frame = await asyncio.wait_for(ws.recv(), timeout=self.idle_timeout_s)
                except TimeoutError as exc:
                    raise IdleTimeout(f"no frames for {self.idle_timeout_s:.0f}s") from exc
                self.session_frames += 1
                self.metrics.on_receive()
                if self.session_frames == 1 and _is_error_frame(frame):
                    raise UpstreamError(_error_text(frame))
                try:
                    self.queue.put_nowait((datetime.now(UTC), frame))
                except asyncio.QueueFull:
                    self.metrics.on_drop()
                self.metrics.queue_depth = self.queue.qsize()

    async def run(self, stop: asyncio.Event) -> None:
        attempt = 0
        while not stop.is_set():
            error: str | None = "connection closed"
            self.session_frames = 0
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # network errors, idle timeouts, upstream errors
                error = f"{type(exc).__name__}: {exc}"
            if stop.is_set():
                break
            # A session that delivered data resets the backoff.
            attempt = 0 if self.session_frames > 1 else attempt + 1
            self.metrics.on_reconnect(error)
            delay = backoff_delay(attempt, self.backoff_initial_s, self.backoff_max_s)
            logger.warning("AIS feed disconnected (%s); reconnecting in %.1fs", error, delay)
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass


def _is_error_frame(frame: str | bytes) -> bool:
    try:
        decoded = json.loads(frame)
    except (ValueError, TypeError):
        return False
    return isinstance(decoded, dict) and "error" in decoded and "MessageType" not in decoded


def _error_text(frame: str | bytes) -> str:
    try:
        return str(json.loads(frame).get("error"))[:200]
    except (ValueError, TypeError, AttributeError):
        return "upstream error"


class Processor:
    """Parse, decode and validate queued frames, then hand records to the writer."""

    def __init__(self, validator: Validator, writer: BatchWriter, metrics: IngestionMetrics,
                 regions: list[Region], emit: Callable[[Any], None] | None = None) -> None:
        self.validator = validator
        self.writer = writer
        self.metrics = metrics
        self.regions = regions
        self.emit = emit

    async def handle(self, received_at: datetime, frame: str | bytes) -> None:
        try:
            msg: Any = json.loads(frame)
        except (ValueError, TypeError):
            self.metrics.on_message("unparseable")
            self.metrics.on_reject("malformed")
            await self.writer.put(Reject("malformed", "unparseable", received_at, detail="invalid JSON"))
            return
        if not isinstance(msg, dict):
            self.metrics.on_reject("malformed")
            return
        msg_type = msg.get("MessageType")
        self.metrics.on_message(msg_type if isinstance(msg_type, str) else "unknown")
        if "error" in msg and msg_type is None:
            self.metrics.last_error = str(msg.get("error"))[:200]
            logger.error("AIS feed error frame: %s", self.metrics.last_error)
            return
        for rec in decode_message(msg, received_at):
            out: PositionFix | StaticReport | Reject
            if isinstance(rec, Reject):
                self.metrics.on_reject(rec.reason)
                out = rec
            elif isinstance(rec, PositionFix):
                out = self.validator.validate_position(rec)
                if isinstance(out, PositionFix):
                    assert out.lat is not None and out.lon is not None
                    out.region = region_of(self.regions, out.lat, out.lon)
                    self.metrics.messages_by_region[out.region] += 1
                    self.metrics.accepted_positions += 1
            else:
                out = self.validator.validate_static(rec)
                if isinstance(out, StaticReport):
                    self.metrics.accepted_static += 1
            await self.writer.put(out)
            if self.emit is not None:
                self.emit(out)


def _install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))


async def _main(role: str, settings: IngestSettings, duration_s: float | None) -> None:
    from ingest.consumer import run_writer
    from ingest.producer import run_producer
    from ship_analytics.kafka import get_kafka_settings

    stop = asyncio.Event()
    _install_signal_handlers(stop)
    if duration_s:
        asyncio.get_running_loop().call_later(duration_s, stop.set)
    run = run_producer if role == "producer" else run_writer
    await run(settings, get_kafka_settings(), stop)


def main(argv: list[str] | None = None) -> None:
    import argparse

    from ingest.config import get_ingest_settings

    parser = argparse.ArgumentParser(description="Open Waters AIS -> Kafka -> TimescaleDB ingestion.")
    parser.add_argument("role", choices=["producer", "writer"])
    parser.add_argument("--duration", type=float, default=None, help="stop after N seconds")
    args = parser.parse_args(argv)
    settings = get_ingest_settings()
    configure_logging(settings.log_level, "json")
    if sys.platform == "win32":
        # psycopg async needs a selector loop on Windows.
        asyncio.run(_main(args.role, settings, args.duration),
                    loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(_main(args.role, settings, args.duration))
