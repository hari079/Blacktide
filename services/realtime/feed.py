"""Bridge from the database to the EventBus.

Live positions normally arrive from Kafka (``services.realtime.kafka_feed``). This feed always
provides anomalies and ingestion status, and it polls positions only when Kafka streaming is off
(``positions=True``). When polling, the writer stamps ``updated_at`` with its transaction start time,
so a transaction can commit *after* rows with later stamps are visible; the feed therefore re-reads a
short overlap window and de-duplicates per vessel on ``event_time``.

Zone entry/exit events are derived here from consecutive updates of the same
vessel, so every API process sees the same transitions.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row
from shapely import prepared
from shapely.geometry import Point, shape

from services.realtime.bus import (
    TOPIC_ANOMALY,
    TOPIC_INGESTION,
    TOPIC_POSITIONS,
    TOPIC_ZONE,
    EventBus,
)
from ship_analytics.logging import get_logger

logger = get_logger("realtime.feed")

POSITIONS_SQL = """
SELECT vl.mmsi, vl.lat, vl.lon, vl.sog_knots, vl.cog_degrees, vl.heading_degrees, vl.nav_status,
       vl.event_time, vl.updated_at, vl.suspect_jump, vl.source, v.vessel_class, v.name
FROM vessel_latest vl LEFT JOIN vessels v USING (mmsi)
WHERE vl.updated_at > %s
ORDER BY vl.updated_at
LIMIT 50000
"""

ANOMALIES_SQL = """
SELECT id, mmsi, type, severity, score, detected_at, window_start, window_end,
       ST_Y(geom::geometry) AS lat, ST_X(geom::geometry) AS lon, evidence, method, status, source
FROM anomalies WHERE detected_at > %s ORDER BY detected_at LIMIT 1000
"""

STATUS_SQL = "SELECT instance, snapshot, updated_at FROM ingestion_status"


def _r1(x: float | None) -> float | None:
    return None if x is None else round(float(x), 1)


def position_event(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "mmsi": r["mmsi"], "lat": round(r["lat"], 6), "lon": round(r["lon"], 6),
        "sog": _r1(r["sog_knots"]), "cog": _r1(r["cog_degrees"]), "heading": r["heading_degrees"],
        "nav_status": r["nav_status"], "event_time": r["event_time"].isoformat(),
        "vessel_class": r["vessel_class"], "name": r["name"], "suspect_jump": r["suspect_jump"],
    }


@dataclass(slots=True)
class _Zone:
    id: int
    name: str
    kind: str
    bounds: tuple[float, float, float, float]
    geom: Any


class ZoneTracker:
    """Entry/exit detection over consecutive updates. First sighting never emits an event."""

    def __init__(self) -> None:
        self.zones: list[_Zone] = []
        self.inside: set[tuple[int, int]] = set()
        self.last: dict[int, dict[str, Any]] = {}

    def load(self, rows: list[dict[str, Any]]) -> None:
        zones = []
        for r in rows:
            g = shape(r["geometry"])
            zones.append(_Zone(r["id"], r["name"], r["kind"], g.bounds, prepared.prep(g)))
        self.zones = zones
        ids = {z.id for z in zones}
        self.inside = {k for k in self.inside if k[0] in ids}

    def update(self, u: dict[str, Any]) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        mmsi = u["mmsi"]
        prev = self.last.get(mmsi)
        self.last[mmsi] = u
        pt = Point(u["lon"], u["lat"])
        for z in self.zones:
            minx, miny, maxx, maxy = z.bounds
            now_in = minx <= u["lon"] <= maxx and miny <= u["lat"] <= maxy and z.geom.covers(pt)
            key = (z.id, mmsi)
            was_in = key in self.inside
            if now_in:
                self.inside.add(key)
            else:
                self.inside.discard(key)
            if prev is not None and now_in != was_in:
                events.append({
                    "zone_id": z.id, "zone_name": z.name, "zone_kind": z.kind, "mmsi": mmsi,
                    "type": "entry" if now_in else "exit", "t": u["event_time"],
                    "before": {k: prev[k] for k in ("event_time", "lat", "lon", "sog", "cog")},
                    "after": {k: u[k] for k in ("event_time", "lat", "lon", "sog", "cog")},
                    "method": "transition between consecutive latest positions (realtime)",
                })
        return events


class DbChangeFeed:
    def __init__(self, dsn: str, bus: EventBus, *, interval_s: float = 1.0, overlap_s: float = 10.0,
                 status_every_s: float = 5.0, zones_every_s: float = 30.0, positions: bool = True) -> None:
        self.dsn = dsn
        self.positions = positions
        self.bus = bus
        self.interval_s = interval_s
        self.overlap = timedelta(seconds=overlap_s)
        self.status_every_s = status_every_s
        self.zones_every_s = zones_every_s
        self.zones = ZoneTracker()
        self._last_event: dict[int, datetime] = {}
        self._seen_anomalies: dict[int, float] = {}
        self._pos_mark: datetime | None = None
        self._anom_mark: datetime | None = None
        self._next_status = 0.0
        self._next_zones = 0.0
        self.polls = 0

    async def _conn(self) -> psycopg.AsyncConnection[dict[str, Any]]:
        return await psycopg.AsyncConnection.connect(self.dsn, autocommit=True, row_factory=dict_row)

    async def poll_once(self, conn: psycopg.AsyncConnection[dict[str, Any]]) -> int:
        """One poll cycle. Returns the number of position updates published."""
        now_mono = time.monotonic()
        db_now = (await (await conn.execute("SELECT now() AS n")).fetchone() or {}).get("n") or datetime.now(UTC)
        if self._pos_mark is None:
            self._pos_mark = db_now - timedelta(seconds=2)
            self._anom_mark = db_now - timedelta(seconds=2)

        if now_mono >= self._next_zones:
            rows = await (await conn.execute(
                "SELECT id, name, kind, ST_AsGeoJSON(geom)::json AS geometry FROM zones")).fetchall()
            self.zones.load(rows)
            self._next_zones = now_mono + self.zones_every_s

        rows = []
        if self.positions:
            rows = await (await conn.execute(POSITIONS_SQL, (self._pos_mark - self.overlap,))).fetchall()
        updates = []
        newest = self._pos_mark
        for r in rows:
            newest = max(newest, r["updated_at"])
            last = self._last_event.get(r["mmsi"])
            if last is not None and r["event_time"] <= last:
                continue
            self._last_event[r["mmsi"]] = r["event_time"]
            updates.append(position_event(r))
        self._pos_mark = newest
        if updates:
            await self.bus.publish(TOPIC_POSITIONS, {"updates": updates, "ts": db_now.isoformat()})
            for u in updates:
                for ev in self.zones.update(u):
                    await self.bus.publish(TOPIC_ZONE, ev)

        assert self._anom_mark is not None
        for a in await (await conn.execute(ANOMALIES_SQL, (self._anom_mark - self.overlap,))).fetchall():
            self._anom_mark = max(self._anom_mark, a["detected_at"])
            if a["id"] in self._seen_anomalies:
                continue
            self._seen_anomalies[a["id"]] = now_mono
            a = dict(a)
            for k in ("detected_at", "window_start", "window_end"):
                a[k] = a[k].isoformat()
            await self.bus.publish(TOPIC_ANOMALY, a)
        if len(self._seen_anomalies) > 10_000:
            cutoff = now_mono - 3600
            self._seen_anomalies = {k: v for k, v in self._seen_anomalies.items() if v > cutoff}

        if now_mono >= self._next_status:
            self._next_status = now_mono + self.status_every_s
            await self.bus.publish(TOPIC_INGESTION, summarize_status(
                await (await conn.execute(STATUS_SQL)).fetchall(), db_now))
        self.polls += 1
        return len(updates)

    async def run(self, stop: asyncio.Event) -> None:
        conn: psycopg.AsyncConnection[dict[str, Any]] | None = None
        backoff = 1.0
        while not stop.is_set():
            try:
                if conn is None or conn.closed:
                    conn = await self._conn()
                await self.poll_once(conn)
                backoff = 1.0
                delay = self.interval_s
            except (psycopg.Error, OSError) as exc:
                logger.warning("realtime feed poll failed: %s", exc)
                if conn is not None:
                    await conn.close()
                conn = None
                delay = backoff
                backoff = min(30.0, backoff * 2)
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except TimeoutError:
                pass
        if conn is not None:
            await conn.close()


def summarize_status(rows: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    if not rows:
        return {"status": "down", "reason": "no ingestion process has reported", "instances": []}
    instances = []
    for r in rows:
        snap = r["snapshot"]
        age = (now - r["updated_at"]).total_seconds()
        status = "down" if age > 30 else ("ok" if snap.get("connected") else "degraded")
        instances.append({
            "instance": r["instance"], "status": status, "snapshot_age_s": round(age, 1),
            "connected": bool(snap.get("connected")) and age <= 30,
            "last_message_age_s": snap.get("last_message_age_s"),
            "messages_per_sec": round(sum((snap.get("messages_per_sec_60s") or {}).values()), 2),
            "dropped_queue_full": snap.get("dropped_queue_full", 0),
        })
    best = min((i["status"] for i in instances), key=["ok", "degraded", "down"].index)
    return {"status": best, "instances": instances}
