"""Batched, idempotent PostgreSQL writer.

Positions go through ``COPY`` into a temp staging table and then
``INSERT ... ON CONFLICT DO NOTHING`` into ``vessel_positions`` (so replays and
retries never duplicate rows). ``vessel_latest`` is only advanced when the new
fix is newer, so late data never overwrites the latest position.

A failed flush keeps its batch and retries with backoff; the bounded buffer then
fills and pushes back on the processor, which in turn makes the receiver drop
(and count) messages instead of blocking the WebSocket.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import psycopg
from psycopg import AsyncConnection

from ingest.metrics import IngestionMetrics
from ingest.mid import flag_for_mmsi, station_kind
from ingest.models import PositionFix, Reject, StaticReport
from ingest.shiptypes import decode_ship_type
from ship_analytics.logging import get_logger

logger = get_logger("ingest.writer")

POS_COLS = (
    "mmsi", "event_time", "received_at", "lat", "lon", "sog_knots", "cog_degrees",
    "heading_degrees", "rot_deg_min", "nav_status", "position_accuracy", "msg_type",
    "suspect_jump", "implied_speed_knots", "is_late", "region", "source",
)

STAGE_DDL = """
CREATE TEMP TABLE IF NOT EXISTS stage_pos (
    mmsi integer, event_time timestamptz, received_at timestamptz,
    lat double precision, lon double precision, sog_knots real, cog_degrees real,
    heading_degrees smallint, rot_deg_min real, nav_status smallint, position_accuracy boolean,
    msg_type text, suspect_jump boolean, implied_speed_knots real, is_late boolean,
    region text, source text
) ON COMMIT DELETE ROWS
"""

INSERT_POSITIONS = f"""
INSERT INTO vessel_positions ({", ".join(POS_COLS)}, geom)
SELECT {", ".join(POS_COLS)}, ST_SetSRID(ST_MakePoint(lon, lat), 4326)::geography
FROM stage_pos
ON CONFLICT ON CONSTRAINT vessel_positions_dedup DO NOTHING
"""

UPSERT_LATEST = """
INSERT INTO vessel_latest AS vl (
    mmsi, event_time, received_at, geom, lat, lon, sog_knots, cog_degrees, heading_degrees,
    rot_deg_min, nav_status, msg_type, suspect_jump, region, vessel_type, source, updated_at)
SELECT DISTINCT ON (s.mmsi)
    s.mmsi, s.event_time, s.received_at, ST_SetSRID(ST_MakePoint(s.lon, s.lat), 4326),
    s.lat, s.lon, s.sog_knots, s.cog_degrees, s.heading_degrees, s.rot_deg_min, s.nav_status,
    s.msg_type, s.suspect_jump, s.region, v.vessel_class, s.source, now()
FROM stage_pos s LEFT JOIN vessels v ON v.mmsi = s.mmsi
WHERE NOT s.is_late
ORDER BY s.mmsi, s.event_time DESC
ON CONFLICT (mmsi) DO UPDATE SET
    event_time = EXCLUDED.event_time, received_at = EXCLUDED.received_at, geom = EXCLUDED.geom,
    lat = EXCLUDED.lat, lon = EXCLUDED.lon, sog_knots = EXCLUDED.sog_knots,
    cog_degrees = EXCLUDED.cog_degrees, heading_degrees = EXCLUDED.heading_degrees,
    rot_deg_min = EXCLUDED.rot_deg_min, nav_status = EXCLUDED.nav_status,
    msg_type = EXCLUDED.msg_type, suspect_jump = EXCLUDED.suspect_jump, region = EXCLUDED.region,
    vessel_type = COALESCE(EXCLUDED.vessel_type, vl.vessel_type), source = EXCLUDED.source,
    updated_at = EXCLUDED.updated_at
WHERE vl.event_time < EXCLUDED.event_time
"""

UPSERT_SEEN = """
INSERT INTO vessels (mmsi, flag_mid, flag_iso2, flag_country, station_kind, first_seen, last_seen, source)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
ON CONFLICT (mmsi) DO UPDATE SET
    first_seen = LEAST(vessels.first_seen, EXCLUDED.first_seen),
    last_seen = GREATEST(vessels.last_seen, EXCLUDED.last_seen)
"""

UPSERT_STATIC = """
INSERT INTO vessels AS v (
    mmsi, imo, name, call_sign, ship_type_code, ship_type_label, vessel_class,
    flag_mid, flag_iso2, flag_country, station_kind, length_m, beam_m, dim_a, dim_b, dim_c, dim_d,
    draught_m, destination, eta, first_seen, last_seen, static_updated_at, static_msg_type,
    information_level, source)
VALUES (%(mmsi)s, %(imo)s, %(name)s, %(call_sign)s, %(ship_type_code)s, %(ship_type_label)s,
    %(vessel_class)s, %(flag_mid)s, %(flag_iso2)s, %(flag_country)s, %(station_kind)s,
    %(length_m)s, %(beam_m)s, %(dim_a)s, %(dim_b)s, %(dim_c)s, %(dim_d)s, %(draught_m)s,
    %(destination)s, %(eta)s, %(observed_at)s, %(observed_at)s, %(observed_at)s, %(msg_type)s,
    %(information_level)s, %(source)s)
ON CONFLICT (mmsi) DO UPDATE SET
    imo = COALESCE(EXCLUDED.imo, v.imo),
    name = COALESCE(EXCLUDED.name, v.name),
    call_sign = COALESCE(EXCLUDED.call_sign, v.call_sign),
    ship_type_code = COALESCE(EXCLUDED.ship_type_code, v.ship_type_code),
    ship_type_label = COALESCE(EXCLUDED.ship_type_label, v.ship_type_label),
    vessel_class = COALESCE(EXCLUDED.vessel_class, v.vessel_class),
    length_m = COALESCE(EXCLUDED.length_m, v.length_m),
    beam_m = COALESCE(EXCLUDED.beam_m, v.beam_m),
    dim_a = COALESCE(EXCLUDED.dim_a, v.dim_a), dim_b = COALESCE(EXCLUDED.dim_b, v.dim_b),
    dim_c = COALESCE(EXCLUDED.dim_c, v.dim_c), dim_d = COALESCE(EXCLUDED.dim_d, v.dim_d),
    draught_m = COALESCE(EXCLUDED.draught_m, v.draught_m),
    destination = CASE WHEN EXCLUDED.static_msg_type = 'ShipStaticData'
                       THEN EXCLUDED.destination ELSE v.destination END,
    eta = CASE WHEN EXCLUDED.static_msg_type = 'ShipStaticData' THEN EXCLUDED.eta ELSE v.eta END,
    information_level = CASE WHEN COALESCE(EXCLUDED.vessel_class, v.vessel_class) = 'military'
                             THEN 'limited' ELSE v.information_level END,
    first_seen = LEAST(v.first_seen, EXCLUDED.first_seen),
    last_seen = GREATEST(v.last_seen, EXCLUDED.last_seen),
    static_updated_at = GREATEST(v.static_updated_at, EXCLUDED.static_updated_at),
    static_msg_type = EXCLUDED.static_msg_type
"""

INSERT_STATIC_HISTORY = """
INSERT INTO vessel_static_history (
    mmsi, observed_at, received_at, msg_type, name, call_sign, imo, ship_type_code,
    length_m, beam_m, draught_m, destination, eta, source)
SELECT %(mmsi)s, %(observed_at)s, %(received_at)s, %(msg_type)s, %(name)s, %(call_sign)s,
       %(imo)s, %(ship_type_code)s, %(length_m)s, %(beam_m)s, %(draught_m)s, %(destination)s,
       %(eta)s, %(source)s
WHERE NOT EXISTS (
    SELECT 1 FROM (
        SELECT name, call_sign, imo, ship_type_code, length_m, beam_m, draught_m, destination, eta
        FROM vessel_static_history
        WHERE mmsi = %(mmsi)s AND msg_type = %(msg_type)s
        ORDER BY observed_at DESC LIMIT 1
    ) last
    WHERE (last.name, last.call_sign, last.imo, last.ship_type_code, last.length_m, last.beam_m,
           last.draught_m, last.destination, last.eta)
      IS NOT DISTINCT FROM
          (%(name)s::text, %(call_sign)s::text, %(imo)s::integer, %(ship_type_code)s::smallint,
           %(length_m)s::smallint, %(beam_m)s::smallint, %(draught_m)s::real,
           %(destination)s::text, %(eta)s::timestamptz)
)
"""

INSERT_REJECT = """
INSERT INTO ais_rejects (received_at, event_time, mmsi, msg_type, reason, detail, raw)
VALUES (%s, %s, %s, %s, %s, %s, %s)
"""

UPSERT_STATUS = """
INSERT INTO ingestion_status (instance, source, regions, snapshot, updated_at)
VALUES (%s, %s, %s, %s, now())
ON CONFLICT (instance) DO UPDATE SET
    source = EXCLUDED.source, regions = EXCLUDED.regions,
    snapshot = EXCLUDED.snapshot, updated_at = EXCLUDED.updated_at
"""

# Raw payloads are kept for rejects that need debugging; duplicates/time skew are not.
_KEEP_RAW = {"malformed", "invalid_mmsi", "lat_out_of_range", "lon_out_of_range"}
_MAX_RAW_BYTES = 4_000


def _static_row(rep: StaticReport) -> dict[str, Any]:
    label, cls = decode_ship_type(rep.ship_type_code)
    mid, flag = flag_for_mmsi(rep.mmsi)
    return {
        "mmsi": rep.mmsi, "imo": rep.imo, "name": rep.name, "call_sign": rep.call_sign,
        "ship_type_code": rep.ship_type_code, "ship_type_label": label, "vessel_class": cls,
        "flag_mid": mid, "flag_iso2": flag.iso2 if flag else None,
        "flag_country": flag.name if flag else None, "station_kind": station_kind(rep.mmsi),
        "length_m": rep.length_m, "beam_m": rep.beam_m, "dim_a": rep.dim_a, "dim_b": rep.dim_b,
        "dim_c": rep.dim_c, "dim_d": rep.dim_d, "draught_m": rep.draught_m,
        "destination": rep.destination, "eta": rep.eta, "observed_at": rep.observed_at,
        "received_at": rep.received_at, "msg_type": rep.msg_type,
        "information_level": "limited" if cls == "military" else "standard",
        "source": rep.source,
    }


def _static_key(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row[k] for k in ("name", "call_sign", "imo", "ship_type_code", "length_m",
                                  "beam_m", "draught_m", "destination", "eta"))


def _raw_json(rej: Reject) -> str | None:
    if rej.raw is None or rej.reason not in _KEEP_RAW:
        return None
    text = json.dumps(rej.raw, default=str)
    return text if len(text) <= _MAX_RAW_BYTES else json.dumps({"truncated": text[:_MAX_RAW_BYTES]})


class BatchWriter:
    def __init__(
        self,
        dsn: str,
        metrics: IngestionMetrics,
        *,
        batch_size: int = 500,
        flush_interval_s: float = 1.0,
        buffer_max: int = 50_000,
    ) -> None:
        self.dsn = dsn
        self.metrics = metrics
        self.batch_size = batch_size
        self.flush_interval_s = flush_interval_s
        self.buffer_max = buffer_max
        self._positions: list[PositionFix] = []
        self._static: list[StaticReport] = []
        self._rejects: list[Reject] = []
        self._conn: AsyncConnection[Any] | None = None
        self._status_conn: AsyncConnection[Any] | None = None
        self._has_data = asyncio.Event()
        self._space = asyncio.Event()
        self._space.set()
        self._static_cache: dict[tuple[int, str], tuple[Any, ...]] = {}
        self._closing = False

    # -- buffer -------------------------------------------------------------
    def _size(self) -> int:
        return len(self._positions) + len(self._static) + len(self._rejects)

    async def put(self, rec: PositionFix | StaticReport | Reject) -> None:
        """Buffer a record; waits (back-pressure) while the buffer is full."""
        while self._size() >= self.buffer_max:
            self._space.clear()
            await self._space.wait()
        if isinstance(rec, PositionFix):
            self._positions.append(rec)
        elif isinstance(rec, StaticReport):
            self._static.append(rec)
        else:
            self._rejects.append(rec)
        self.metrics.writer_buffer = self._size()
        if self._size() >= self.batch_size:
            self._has_data.set()

    # -- connection -----------------------------------------------------------
    async def _connection(self) -> AsyncConnection[Any]:
        if self._conn is None or self._conn.closed:
            self._conn = await AsyncConnection.connect(self.dsn)
            await self._conn.execute(STAGE_DDL)
            await self._conn.commit()
        return self._conn

    async def fetch_state(self, since_s: float = 3600.0) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]]]:
        """Return recent latest positions and known vessel classes for priming the validator."""
        conn = await self._connection()
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT mmsi, event_time, lat, lon FROM vessel_latest "
                "WHERE event_time > now() - make_interval(secs => %s) AND lat IS NOT NULL",
                (since_s,),
            )
            latest = await cur.fetchall()
            await cur.execute("SELECT mmsi, vessel_class FROM vessels WHERE vessel_class IS NOT NULL")
            classes = await cur.fetchall()
        await conn.commit()
        return latest, classes

    # -- flushing -------------------------------------------------------------
    async def flush(self) -> None:
        positions, statics, rejects = self._positions, self._static, self._rejects
        if not (positions or statics or rejects):
            return
        self._positions, self._static, self._rejects = [], [], []
        static_rows = self._dedupe_static(statics)
        attempt = 0
        while True:
            try:
                started = time.perf_counter()
                written = await self._write(positions, static_rows, rejects)
                self.metrics.last_flush_ms = round((time.perf_counter() - started) * 1000, 1)
                for k, v in written.items():
                    self.metrics.rows_written[k] += v
                break
            except (psycopg.OperationalError, psycopg.InterfaceError) as exc:
                # Connection-level failure: keep the batch and retry until the DB is back.
                attempt += 1
                self.metrics.write_failures += 1
                delay = min(30.0, 0.5 * 2 ** min(attempt, 6)) * random.uniform(0.8, 1.2)
                logger.warning("db write failed (attempt %d): %s; retrying in %.1fs", attempt, exc, delay)
                if self._conn is not None:
                    await self._conn.close()
                self._conn = None
                if self._closing and attempt >= 3:
                    logger.error("dropping %d buffered records on shutdown", len(positions) + len(statics))
                    break
                await asyncio.sleep(delay)
            except psycopg.Error:
                # Data-level failure: do not loop forever on a poison batch.
                self.metrics.write_failures += 1
                logger.exception("db write rejected batch of %d positions", len(positions))
                self._static_cache.clear()
                if self._conn is not None:
                    await self._conn.rollback()
                break
        self.metrics.writer_buffer = self._size()
        self._space.set()

    async def _write(
        self,
        positions: Sequence[PositionFix],
        static_rows: list[dict[str, Any]],
        rejects: Sequence[Reject],
    ) -> dict[str, int]:
        conn = await self._connection()
        written: dict[str, int] = {}
        async with conn.transaction():
            async with conn.cursor() as cur:
                # Static first so vessel_latest.vessel_type can pick up a new class in the same batch.
                if static_rows:
                    await cur.executemany(UPSERT_STATIC, static_rows)
                    await cur.executemany(INSERT_STATIC_HISTORY, static_rows)
                    written["vessels_static"] = len(static_rows)

                if positions:
                    async with cur.copy(f"COPY stage_pos ({', '.join(POS_COLS)}) FROM STDIN") as copy:
                        for p in positions:
                            await copy.write_row((
                                p.mmsi, p.event_time, p.received_at, round(p.lat or 0.0, 6),
                                round(p.lon or 0.0, 6), p.sog, p.cog,
                                None if p.heading is None else int(p.heading), p.rot, p.nav_status,
                                p.position_accuracy, p.msg_type, p.suspect_jump,
                                p.implied_speed_knots, p.is_late, p.region, p.source,
                            ))
                    await cur.execute(INSERT_POSITIONS)
                    written["vessel_positions"] = cur.rowcount
                    await cur.executemany(UPSERT_SEEN, self._seen_rows(positions))
                    await cur.execute(UPSERT_LATEST)
                    written["vessel_latest"] = cur.rowcount

                if rejects:
                    await cur.executemany(INSERT_REJECT, [
                        (r.received_at, r.event_time, r.mmsi, r.msg_type, r.reason,
                         r.detail, _raw_json(r)) for r in rejects
                    ])
                    written["ais_rejects"] = len(rejects)
        return written

    def _dedupe_static(self, statics: Sequence[StaticReport]) -> list[dict[str, Any]]:
        """Keep the newest report per (mmsi, msg_type) and drop unchanged repeats."""
        newest: dict[tuple[int, str], dict[str, Any]] = {}
        for rep in statics:
            newest[(rep.mmsi, rep.msg_type)] = _static_row(rep)
        rows = []
        for key, row in newest.items():
            content = _static_key(row)
            if self._static_cache.get(key) == content:
                continue
            self._static_cache[key] = content
            rows.append(row)
        return rows

    @staticmethod
    def _seen_rows(positions: Sequence[PositionFix]) -> list[tuple[Any, ...]]:
        span: dict[int, tuple[datetime, datetime]] = {}
        for p in positions:
            assert p.event_time is not None
            lo, hi = span.get(p.mmsi, (p.event_time, p.event_time))
            span[p.mmsi] = (min(lo, p.event_time), max(hi, p.event_time))
        rows = []
        for mmsi, (lo, hi) in sorted(span.items()):
            mid, flag = flag_for_mmsi(mmsi)
            rows.append((mmsi, mid, flag.iso2 if flag else None, flag.name if flag else None,
                         station_kind(mmsi), lo, hi, "aisstream"))
        return rows

    async def write_status(self, instance: str, regions: list[str], source: str) -> None:
        """Upsert the metrics snapshot on a dedicated autocommit connection.

        It must not share the batch connection: a flush transaction may be open
        on it concurrently.
        """
        try:
            if self._status_conn is None or self._status_conn.closed:
                self._status_conn = await AsyncConnection.connect(self.dsn, autocommit=True)
            await self._status_conn.execute(UPSERT_STATUS, (
                instance, source, json.dumps(regions), json.dumps(self.metrics.snapshot()),
            ))
        except psycopg.Error as exc:
            logger.warning("could not write ingestion status: %s", exc)
            if self._status_conn is not None:
                await self._status_conn.close()
            self._status_conn = None

    async def run(self, stop: asyncio.Event) -> None:
        """Flush every ``batch_size`` records or ``flush_interval_s`` seconds until stopped."""
        while not stop.is_set():
            try:
                await asyncio.wait_for(self._has_data.wait(), timeout=self.flush_interval_s)
            except TimeoutError:
                pass
            self._has_data.clear()
            await self.flush()

    async def close(self) -> None:
        self._closing = True
        await self.flush()
        for conn in (self._conn, self._status_conn):
            if conn is not None and not conn.closed:
                await conn.close()
