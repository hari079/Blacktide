"""Live AISStream ingestion: WebSocket receiver -> bounded queue -> validator -> batch writer.

* The receiver only reads frames and ``put_nowait``s them; it never awaits the DB.
  A full queue drops the frame and increments ``dropped_queue_full``.
* Reconnect with exponential backoff and full jitter; an idle stream (no frames
  for ``idle_timeout_s``) is treated as a dead connection.
* The subscription message (which contains the API key) is never logged.

Run: ``python -m ingest`` (see ``ingest/__main__.py``).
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
from ingest.regions import Region, load_regions, region_of, subscription_boxes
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
    ) -> None:
        self.url = url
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
                           ping_timeout=20, close_timeout=5) as ws:
            # AISStream closes connections that do not subscribe within ~3 s.
            await ws.send(self._subscription)
            self.connections += 1
            self.metrics.connected = True
            logger.info("connected to AISStream (connection #%d)", self.connections)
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
            logger.warning("AISStream disconnected (%s); reconnecting in %.1fs", error, delay)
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
                 regions: list[Region]) -> None:
        self.validator = validator
        self.writer = writer
        self.metrics = metrics
        self.regions = regions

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
            logger.error("AISStream error frame: %s", self.metrics.last_error)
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

    async def run(self, queue: asyncio.Queue[QueueItem]) -> None:
        while True:
            received_at, frame = await queue.get()
            try:
                await self.handle(received_at, frame)
            except Exception:  # never let one bad frame kill the pipeline
                logger.exception("failed to process frame")
                self.metrics.on_reject("processing_error")
            finally:
                queue.task_done()
                self.metrics.queue_depth = queue.qsize()


async def run_ingestion(settings: IngestSettings, stop: asyncio.Event | None = None) -> IngestionMetrics:
    if settings.data_mode != "live":
        raise RuntimeError("AISStream ingestion only runs with DATA_MODE=live")
    if settings.aisstream_api_key is None or not settings.aisstream_api_key.get_secret_value():
        raise RuntimeError("AISSTREAM_API_KEY is not set")

    stop = stop or asyncio.Event()
    regions = load_regions(settings.regions_file, settings.allow_global)
    metrics = IngestionMetrics()
    metrics.queue_max = settings.queue_max
    queue: asyncio.Queue[QueueItem] = asyncio.Queue(maxsize=settings.queue_max)
    validator = Validator(
        metrics,
        max_future_s=settings.max_future_s,
        max_age_s=settings.max_age_s,
        jump_knots={"default": settings.jump_speed_knots},
        dedup_cache_size=settings.dedup_cache_size,
    )
    writer = BatchWriter(settings.database_url, metrics, batch_size=settings.batch_size,
                         flush_interval_s=settings.flush_interval_s,
                         buffer_max=settings.writer_buffer_max)
    latest, classes = await writer.fetch_state()
    for mmsi, event_time, lat, lon in latest:
        validator.prime_last(mmsi, event_time, lat, lon)
    for mmsi, vessel_class in classes:
        validator.prime_class(mmsi, vessel_class)
    region_ids = [r.id for r in regions]
    logger.info("starting ingestion regions=%s primed_vessels=%d", region_ids, len(latest))

    receiver = AISStreamReceiver(
        settings.aisstream_url, settings.aisstream_api_key.get_secret_value(),
        subscription_boxes(regions), queue, metrics,
        idle_timeout_s=settings.idle_timeout_s, backoff_initial_s=settings.backoff_initial_s,
        backoff_max_s=settings.backoff_max_s,
    )
    processor = Processor(validator, writer, metrics, regions)

    async def status_loop() -> None:
        while not stop.is_set():
            metrics.queue_depth = queue.qsize()
            await writer.write_status(settings.instance, region_ids, "aisstream")
            try:
                await asyncio.wait_for(stop.wait(), timeout=settings.status_interval_s)
            except TimeoutError:
                pass

    recv_task = asyncio.create_task(receiver.run(stop), name="receiver")
    proc_task = asyncio.create_task(processor.run(queue), name="processor")
    writer_task = asyncio.create_task(writer.run(stop), name="writer")
    status_task = asyncio.create_task(status_loop(), name="status")

    await stop.wait()
    logger.info("shutting down: draining %d queued frames", queue.qsize())
    recv_task.cancel()
    try:
        await asyncio.wait_for(queue.join(), timeout=15)
    except TimeoutError:
        logger.warning("drain timed out with %d frames left", queue.qsize())
    for task in (proc_task, writer_task, status_task, recv_task):
        task.cancel()
    await asyncio.gather(recv_task, proc_task, writer_task, status_task, return_exceptions=True)
    metrics.connected = False
    await writer.write_status(settings.instance, region_ids, "aisstream")
    await writer.close()
    logger.info("ingestion stopped: %s", json.dumps(metrics.snapshot()["rows_written"]))
    return metrics


def _install_signal_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):  # Windows
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))


async def _main(settings: IngestSettings, duration_s: float | None) -> None:
    stop = asyncio.Event()
    _install_signal_handlers(stop)
    if duration_s:
        asyncio.get_running_loop().call_later(duration_s, stop.set)
    await run_ingestion(settings, stop)


def main(argv: list[str] | None = None) -> None:
    import argparse

    from ingest.config import get_ingest_settings

    parser = argparse.ArgumentParser(description="Ingest live AIS data from AISStream into PostgreSQL.")
    parser.add_argument("--duration", type=float, default=None, help="stop after N seconds")
    args = parser.parse_args(argv)
    settings = get_ingest_settings()
    configure_logging(settings.log_level, "json")
    if sys.platform == "win32":
        # psycopg async needs a selector loop on Windows.
        asyncio.run(_main(settings, args.duration),
                    loop_factory=lambda: asyncio.SelectorEventLoop())
    else:
        asyncio.run(_main(settings, args.duration))
