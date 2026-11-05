"""Integration tests against a real PostgreSQL/TimescaleDB.

Set ``INGEST_TEST_DATABASE_URL`` (a throwaway database; it is migrated down and
up) to run, e.g. ``postgresql://ship:ship_dev_password@127.0.0.1:5433/ship_test``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from ingest.decode import decode_message
from ingest.metrics import IngestionMetrics
from ingest.models import PositionFix, Reject, StaticReport
from ingest.validate import Validator
from ingest.writer import BatchWriter

DSN = os.environ.get("INGEST_TEST_DATABASE_URL")
ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")


def _alembic(*args: str) -> None:
    subprocess.run(
        [sys.executable, "-m", "alembic", "-x", f"url={DSN}", *args],
        cwd=ROOT, check=True, capture_output=True,
    )


@pytest.fixture(scope="module")
def migrated() -> None:
    _alembic("downgrade", "base")
    _alembic("upgrade", "head")
    # Migrations must also be reversible and re-runnable from empty.
    _alembic("downgrade", "base")
    _alembic("upgrade", "head")


@pytest.fixture
def clean(migrated: None) -> None:
    assert DSN
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("TRUNCATE vessel_positions, vessel_latest, vessels, vessel_static_history, "
                     "ais_rejects, ingestion_status")


def _now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def _fix(mmsi: int, t: datetime, lat: float, **kw: object) -> PositionFix:
    return PositionFix(mmsi=mmsi, event_time=t, received_at=_now(), lat=lat, lon=-1.0,
                       msg_type="PositionReport", sog=10.0, **kw)  # type: ignore[arg-type]


def _q(sql: str, *args: object) -> list[tuple]:
    assert DSN
    with psycopg.connect(DSN) as conn:
        return conn.execute(sql, args).fetchall()


@pytest.mark.asyncio
async def test_positions_idempotent_and_latest(clean: None) -> None:
    assert DSN
    t = _now() - timedelta(minutes=5)
    w = BatchWriter(DSN, IngestionMetrics())
    for _ in range(2):  # second identical batch must not duplicate rows
        await w.put(_fix(232000001, t, 50.0))
        await w.put(_fix(232000001, t + timedelta(seconds=30), 50.01))
        await w.flush()
    await w.close()
    assert _q("SELECT count(*) FROM vessel_positions")[0][0] == 2
    assert _q("SELECT lat, flag_iso2 FROM vessel_latest JOIN vessels USING (mmsi)")[0] == (50.01, "GB")
    src = _q("SELECT DISTINCT source FROM vessel_positions")
    assert src == [("aisstream",)]


@pytest.mark.asyncio
async def test_late_fix_stored_but_latest_unchanged(clean: None) -> None:
    assert DSN
    t = _now() - timedelta(minutes=5)
    w = BatchWriter(DSN, IngestionMetrics())
    await w.put(_fix(232000002, t, 50.0))
    await w.flush()
    await w.put(_fix(232000002, t - timedelta(minutes=2), 49.0, is_late=True))
    # Even unflagged older data must not move vessel_latest backwards.
    await w.put(_fix(232000002, t - timedelta(minutes=3), 48.0))
    await w.flush()
    await w.close()
    assert _q("SELECT count(*) FROM vessel_positions WHERE mmsi = 232000002")[0][0] == 3
    assert _q("SELECT lat FROM vessel_latest WHERE mmsi = 232000002")[0][0] == 50.0


@pytest.mark.asyncio
async def test_static_upsert_history_and_limited_military(clean: None) -> None:
    assert DSN
    now = _now()
    w = BatchWriter(DSN, IngestionMetrics())
    base = dict(mmsi=232000003, received_at=now, msg_type="ShipStaticData", name="HMS TEST",
                ship_type_code=35, dim_a=100, dim_b=50, dim_c=10, dim_d=10, destination="PORTSMOUTH")
    await w.put(StaticReport(observed_at=now - timedelta(minutes=3), **base))  # type: ignore[arg-type]
    await w.flush()
    await w.put(StaticReport(observed_at=now - timedelta(minutes=2), **base))  # type: ignore[arg-type]
    await w.flush()
    changed = {**base, "destination": "PLYMOUTH"}
    await w.put(StaticReport(observed_at=now - timedelta(minutes=1), **changed))  # type: ignore[arg-type]
    await w.flush()
    await w.close()
    row = _q("SELECT name, vessel_class, information_level, length_m, beam_m, destination, "
             "flag_country FROM vessels WHERE mmsi = 232000003")[0]
    assert row == ("HMS TEST", "military", "limited", 150, 20, "PLYMOUTH", "United Kingdom")
    history = _q("SELECT destination FROM vessel_static_history WHERE mmsi = 232000003 ORDER BY observed_at")
    assert history == [("PORTSMOUTH",), ("PLYMOUTH",)]  # unchanged repeat not stored


@pytest.mark.asyncio
async def test_rejects_persisted(clean: None) -> None:
    assert DSN
    w = BatchWriter(DSN, IngestionMetrics())
    await w.put(Reject("lat_out_of_range", "PositionReport", _now(), 232000004, _now(), "95.0",
                       raw={"x": 1}))
    await w.put(Reject("duplicate", "PositionReport", _now(), 232000004, _now(), raw={"x": 1}))
    await w.flush()
    await w.close()
    rows = _q("SELECT reason, raw IS NOT NULL FROM ais_rejects ORDER BY reason")
    assert rows == [("duplicate", False), ("lat_out_of_range", True)]


@pytest.mark.asyncio
async def test_recorded_traffic_end_to_end(clean: None, recorded_messages: list[dict]) -> None:
    """Real recorded AISStream traffic through validator + writer; replay twice = same rows."""
    assert DSN
    # Shift recorded timestamps to "now" so they are inside the freshness window.
    ref = datetime(2026, 11, 4, 18, 5, 50, tzinfo=UTC)
    shift = _now() - ref
    for _ in range(2):
        v, w = Validator(IngestionMetrics()), BatchWriter(DSN, IngestionMetrics())
        for msg in recorded_messages:
            for rec in decode_message(msg, ref):
                if isinstance(rec, PositionFix):
                    assert rec.event_time
                    rec.event_time += shift
                    rec.received_at += shift
                    await w.put(v.validate_position(rec))
                elif isinstance(rec, StaticReport):
                    assert rec.observed_at
                    rec.observed_at += shift
                    rec.received_at += shift
                    await w.put(v.validate_static(rec))
        await w.close()
    positions, vessels = _q("SELECT (SELECT count(*) FROM vessel_positions), (SELECT count(*) FROM vessels)")[0]
    assert positions == 107
    assert vessels >= 100
    # 25 named via ShipStaticData + 7 via StaticDataReport part A (distinct MMSIs).
    assert _q("SELECT count(*) FROM vessels WHERE name IS NOT NULL")[0][0] == 32


def test_audit_log_append_only_and_chained(migrated: None) -> None:
    assert DSN
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("INSERT INTO audit_log (actor, action, details) VALUES ('t', 'a', '{}')")
        conn.execute("INSERT INTO audit_log (actor, action, details) VALUES ('t', 'b', '{}')")
        rows = conn.execute("SELECT prev_hash, hash FROM audit_log ORDER BY id DESC LIMIT 2").fetchall()
        assert rows[0][0] == rows[1][1]  # newest.prev_hash == previous.hash
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("UPDATE audit_log SET actor = 'x'")
        with pytest.raises(psycopg.errors.RaiseException):
            conn.execute("DELETE FROM audit_log")


def test_history_query_under_200ms(migrated: None) -> None:
    """24 h of 10 s fixes for one vessel among others; query must be < 200 ms."""
    assert DSN
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("TRUNCATE vessel_positions")
        conn.execute(
            """
            INSERT INTO vessel_positions (mmsi, event_time, received_at, lat, lon, geom, msg_type, source)
            SELECT m, t, t, 50 + (extract(epoch FROM t - now()) / 1e6) + m % 7 * 0.01, -1.0,
                   ST_SetSRID(ST_MakePoint(-1.0, 50), 4326)::geography, 'PositionReport', 'derived'
            FROM generate_series(232100000, 232100019) m,
                 generate_series(now() - interval '24 hours', now(), interval '10 seconds') t
            """
        )
        conn.execute("ANALYZE vessel_positions")
        timings = []
        for _ in range(5):
            start = time.perf_counter()
            rows = conn.execute(
                "SELECT event_time, lat, lon, sog_knots, cog_degrees FROM vessel_positions "
                "WHERE mmsi = %s AND event_time >= now() - interval '24 hours' ORDER BY event_time",
                (232100007,),
            ).fetchall()
            timings.append(time.perf_counter() - start)
        simplified = conn.execute(
            "SELECT ST_NPoints(vessel_track_simplified(%s, now() - interval '24 hours', now()))",
            (232100007,),
        ).fetchone()
        conn.execute("TRUNCATE vessel_positions")
    assert len(rows) >= 8_600
    assert min(timings) < 0.2, timings
    assert simplified and simplified[0] < len(rows)


@pytest.mark.asyncio
async def test_status_write_concurrent_with_flush(clean: None) -> None:
    """Regression: status upserts must not touch the batch connection's open transaction."""
    import asyncio

    assert DSN
    metrics = IngestionMetrics()
    w = BatchWriter(DSN, metrics)
    t = _now() - timedelta(minutes=5)
    for i in range(20):
        for j in range(50):
            await w.put(_fix(232200000 + j, t + timedelta(seconds=i), 50.0 + i * 0.001))
        await asyncio.gather(w.flush(), w.write_status("test", ["r"], "aisstream"))
    await w.close()
    assert metrics.write_failures == 0
    assert _q("SELECT count(*) FROM vessel_positions")[0][0] == 1000
    assert _q("SELECT instance FROM ingestion_status") == [("test",)]
