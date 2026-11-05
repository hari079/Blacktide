"""In-process ingestion metrics. Snapshotted to ``ingestion_status`` for the API."""

from __future__ import annotations

import time
from collections import Counter, deque
from datetime import UTC, datetime
from typing import Any

from ship_analytics import metrics as prom


class RateMeter:
    """Events/second over a sliding window, using one-second buckets."""

    def __init__(self, window_s: int = 60) -> None:
        self.window_s = window_s
        self._buckets: deque[tuple[int, Counter[str]]] = deque()

    def mark(self, key: str, n: int = 1, now: float | None = None) -> None:
        sec = int(now if now is not None else time.monotonic())
        if not self._buckets or self._buckets[-1][0] != sec:
            self._buckets.append((sec, Counter()))
        self._buckets[-1][1][key] += n
        self._trim(sec)

    def _trim(self, sec: int) -> None:
        while self._buckets and self._buckets[0][0] <= sec - self.window_s:
            self._buckets.popleft()

    def rates(self, now: float | None = None) -> dict[str, float]:
        sec = int(now if now is not None else time.monotonic())
        self._trim(sec)
        total: Counter[str] = Counter()
        for _, c in self._buckets:
            total.update(c)
        return {k: round(v / self.window_s, 3) for k, v in sorted(total.items())}


class IngestionMetrics:
    def __init__(self) -> None:
        self.started_at = datetime.now(UTC)
        self.messages_total: Counter[str] = Counter()
        self.messages_by_region: Counter[str] = Counter()
        self.rejects_total: Counter[str] = Counter()
        self.flags_total: Counter[str] = Counter()
        self.accepted_positions = 0
        self.accepted_static = 0
        self.dropped_queue_full = 0
        self.reconnects = 0
        self.connected = False
        self.last_message_monotonic: float | None = None
        self.last_message_at: datetime | None = None
        self.last_error: str | None = None
        self.rows_written: Counter[str] = Counter()
        self.write_failures = 0
        self.last_flush_ms: float | None = None
        self.queue_depth = 0
        self.queue_max = 0
        self.writer_buffer = 0
        self.rate = RateMeter(60)
        self.reject_rate = RateMeter(60)

    # -- receiver ----------------------------------------------------------
    def on_receive(self) -> None:
        """Called by the receiver for every frame, before any parsing."""
        self.last_message_monotonic = time.monotonic()
        self.last_message_at = datetime.now(UTC)

    def on_message(self, msg_type: str) -> None:
        self.messages_total[msg_type] += 1
        self.rate.mark(msg_type)
        prom.counter("ingest_messages_total", labels={"type": msg_type})

    def on_drop(self) -> None:
        self.dropped_queue_full += 1
        prom.counter("ingest_dropped_total", labels={"reason": "queue_full"})

    def on_reconnect(self, error: str | None) -> None:
        self.reconnects += 1
        self.connected = False
        self.last_error = error
        prom.counter("ingest_reconnects_total")

    # -- validation --------------------------------------------------------
    def on_reject(self, reason: str) -> None:
        self.rejects_total[reason] += 1
        self.reject_rate.mark(reason)
        prom.counter("ingest_rejects_total", labels={"reason": reason})

    def on_flag(self, flag: str) -> None:
        self.flags_total[flag] += 1
        prom.counter("ingest_flags_total", labels={"flag": flag})

    # -- snapshot ----------------------------------------------------------
    def last_message_age_s(self) -> float | None:
        if self.last_message_monotonic is None:
            return None
        return round(time.monotonic() - self.last_message_monotonic, 2)

    def snapshot(self) -> dict[str, Any]:
        msgs = sum(self.messages_total.values())
        rejects = sum(self.rejects_total.values())
        return {
            "started_at": self.started_at.isoformat(),
            "connected": self.connected,
            "reconnect_count": self.reconnects,
            "last_error": self.last_error,
            "last_message_at": self.last_message_at.isoformat() if self.last_message_at else None,
            "last_message_age_s": self.last_message_age_s(),
            "messages_total": dict(self.messages_total),
            "messages_per_sec_60s": self.rate.rates(),
            "messages_by_region": dict(self.messages_by_region),
            "accepted_positions": self.accepted_positions,
            "accepted_static": self.accepted_static,
            "rejects_total": dict(self.rejects_total),
            "rejects_per_sec_60s": self.reject_rate.rates(),
            "reject_rate": round(rejects / msgs, 4) if msgs else 0.0,
            "flags_total": dict(self.flags_total),
            "queue_depth": self.queue_depth,
            "queue_max": self.queue_max,
            "dropped_queue_full": self.dropped_queue_full,
            "writer_buffer": self.writer_buffer,
            "rows_written": dict(self.rows_written),
            "write_failures": self.write_failures,
            "last_flush_ms": self.last_flush_ms,
        }
