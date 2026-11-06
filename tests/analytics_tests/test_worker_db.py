"""Analytics worker end-to-end against a throwaway database (INGEST_TEST_DATABASE_URL).

The scenario below is a synthetic test fixture written only to the test database.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import pytest_asyncio

from analytics.geo import destination
from analytics.worker import AnalyticsWorker, WorkerSettings

DSN = os.environ.get("INGEST_TEST_DATABASE_URL")
ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")

C1, T1, T2, K1, K2, D1, Z1 = 232500001, 232500002, 232500003, 232500004, 232500005, 232500006, 232500007
SERVICE = "worker-test-token"


def sql(q: str, *args: Any) -> list[tuple[Any, ...]]:
    assert DSN
    with psycopg.connect(DSN, autocommit=True) as conn:
        cur = conn.execute(q, args or None)
        return cur.fetchall() if cur.description else []


def vessel(mmsi: int, cls: str, length: int, name: str, now: datetime) -> None:
    sql("""INSERT INTO vessels (mmsi, name, vessel_class, length_m, first_seen, last_seen, station_kind)
           VALUES (%s, %s, %s, %s, %s, %s, 'ship')""", mmsi, name, cls, length, now - timedelta(hours=5), now)


def track(mmsi: int, fixes: list[tuple[datetime, float, float, float, float, int, bool]]) -> None:
    assert DSN
    with psycopg.connect(DSN, autocommit=True) as conn, conn.cursor() as cur:
        cur.executemany("""
            INSERT INTO vessel_positions (mmsi, event_time, received_at, lat, lon, geom, sog_knots, cog_degrees,
                nav_status, msg_type, suspect_jump, region, source)
            VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s, %s, %s,
                    'PositionReport', %s, 'english_channel', 'aisstream')""",
            [(mmsi, t, t, la, lo, lo, la, s, c, n, j) for t, la, lo, s, c, n, j in fixes])
        conn.execute("""
            INSERT INTO vessel_latest (mmsi, event_time, received_at, geom, lat, lon, sog_knots, cog_degrees,
                nav_status, region, source, updated_at)
            SELECT mmsi, event_time, received_at, geom::geometry, lat, lon, sog_knots, cog_degrees, nav_status,
                   region, source, now()
            FROM vessel_positions WHERE mmsi = %s ORDER BY event_time DESC LIMIT 1
            ON CONFLICT (mmsi) DO UPDATE SET event_time = EXCLUDED.event_time, geom = EXCLUDED.geom,
                lat = EXCLUDED.lat, lon = EXCLUDED.lon, sog_knots = EXCLUDED.sog_knots,
                cog_degrees = EXCLUDED.cog_degrees, updated_at = now()""", (mmsi,))


def port(name: str, lat: float, lon: float) -> int:
    rows = sql("""INSERT INTO ports (name, geom, center, source, source_ref)
                  VALUES (%s, ST_Multi(ST_Buffer(ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, 2000)::geometry)::geography,
                          ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, 'test', 'fixture') RETURNING id""",
               name, lon, lat, lon, lat)
    return int(rows[0][0])


@pytest.fixture(scope="module")
def scenario() -> dict[str, Any]:
    assert DSN
    subprocess.run([sys.executable, "-m", "alembic", "-x", f"url={DSN}", "upgrade", "head"],
                   cwd=ROOT, check=True, capture_output=True)
    sql("""TRUNCATE vessel_positions, vessel_latest, vessels, vessel_static_history, anomalies, ports, zones,
           port_calls, voyages, baselines, class_density, analytics_runs, analytics_snapshots, api_users CASCADE""")
    now = sql("SELECT date_trunc('second', now())")[0][0]
    for m, cls, ln, nm in ((C1, "cargo", 200, "CARGO ONE"), (T1, "tanker", 180, "TANKER ONE"),
                           (T2, "tanker", 150, "TANKER TWO"), (K1, "cargo", 190, "KAPPA ONE"),
                           (K2, "cargo", 210, "KAPPA TWO"), (D1, "cargo", 120, "DARK ONE"), (Z1, "cargo", 90, "ZED")):
        vessel(m, cls, ln, nm, now)

    # C1: moored at Alpha (40 min) -> 10 nm east at 10 kn -> moored at Bravo (40 min); one GPS jump.
    a_lat, a_lon = 50.0, -1.5
    b_lat, b_lon = destination(a_lat, a_lon, 90, 10)
    pa, pb = port("Alpha", a_lat, a_lon), port("Bravo", b_lat, b_lon)
    t = now - timedelta(minutes=150)
    fixes = []
    for i in range(40):
        fixes.append((t + timedelta(minutes=i), a_lat, a_lon, 0.0, 0.0, 5, False))
    for i in range(60):
        la, lo = destination(a_lat, a_lon, 90, 10 * (i + 1) / 60)
        fixes.append((t + timedelta(minutes=40 + i), la, lo, 10.0, 90.0, 0, False))
    for i in range(40):
        fixes.append((t + timedelta(minutes=100 + i), b_lat, b_lon, 0.0, 0.0, 5, False))
    jt = fixes[70][0] + timedelta(seconds=20)
    fixes.append((jt, 51.0, -1.2, 10.0, 90.0, 0, True))  # ingest-flagged teleport
    track(C1, fixes)
    sql("""INSERT INTO vessel_static_history (mmsi, observed_at, received_at, msg_type, name)
           VALUES (%s, %s, %s, 'ShipStaticData', 'CARGO ONE'), (%s, %s, %s, 'ShipStaticData', 'CARGO 1')""",
        C1, now - timedelta(hours=3), now - timedelta(hours=3), C1, now - timedelta(hours=1), now - timedelta(hours=1))

    # T1/T2: drift together 0.12 nm apart for 70 min, outside ports (rendezvous).
    r_lat, r_lon = 50.3, -2.5
    for m, dlat in ((T1, 0.0), (T2, 0.002)):
        track(m, [(now - timedelta(minutes=80 - i), r_lat + dlat, r_lon, 0.3, 0.0, 0, False) for i in range(71)])

    # K1/K2: head-on, 1.5 nm apart, both 10 kn, fixes now (collision risk).
    k_lat, k_lon = 50.6, -3.5
    k2_lat, k2_lon = destination(k_lat, k_lon, 90, 1.5)
    track(K1, [(now - timedelta(seconds=30), k_lat, k_lon, 10.0, 90.0, 0, False)])
    track(K2, [(now - timedelta(seconds=20), k2_lat, k2_lon, 10.0, 270.0, 0, False)])

    # D1: last heard 2 h ago mid-Channel while T1/T2 (within 20 nm) keep reporting.
    d_lat, d_lon = destination(r_lat, r_lon, 0, 5)
    track(D1, [(now - timedelta(minutes=125 + i), d_lat, d_lon, 11.0, 0.0, 0, False) for i in range(5)])

    # Z1: crosses into a zone with an entry alert rule for cargo, 3 min ago.
    sql("""INSERT INTO zones (name, kind, geom, alert_rules, source) VALUES ('Watch box', 'user',
           ST_Multi(ST_MakeEnvelope(-4.6, 49.4, -4.4, 49.6, 4326))::geography,
           '{"on": ["entry"], "classes": ["cargo"], "severity": "medium"}', 'user')""")
    track(Z1, [(now - timedelta(minutes=6), 49.5, -4.7, 8.0, 90.0, 0, False),
               (now - timedelta(minutes=3), 49.5, -4.5, 8.0, 90.0, 0, False)])
    return {"now": now, "alpha": pa, "bravo": pb}


@pytest_asyncio.fixture
async def worker(scenario: dict[str, Any]) -> AsyncIterator[tuple[AnalyticsWorker, Any]]:
    assert DSN
    w = AnalyticsWorker(WorkerSettings(database_url=DSN, regions_file=str(ROOT / "config" / "regions.yaml")))
    conn = await w.conn()
    await w.refresh_context(conn)
    yield w, conn
    await conn.close()


def anomalies(type_: str) -> list[tuple[Any, ...]]:
    return sql("SELECT mmsi, severity, evidence FROM anomalies WHERE type = %s ORDER BY mmsi", type_)


@pytest.mark.asyncio
async def test_worker_end_to_end(worker: tuple[AnalyticsWorker, Any], scenario: dict[str, Any]) -> None:
    w, conn = worker
    await w.job_baselines(conn)
    log = await w.job_vessels(conn)
    assert log.vessels == 7

    calls = sql("SELECT p.name, c.kind FROM port_calls c JOIN ports p ON p.id = c.port_id WHERE c.mmsi = %s "
                "ORDER BY c.arrival", C1)
    assert calls == [("Alpha", "moored"), ("Bravo", "moored")]
    voy = sql("SELECT origin_port_id, destination_port_id, complete, round(distance_nm) FROM voyages WHERE mmsi = %s", C1)
    assert voy == [(scenario["alpha"], scenario["bravo"], True, 10)]

    jump = anomalies("position_jump")
    assert [r[0] for r in jump] == [C1] and jump[0][2]["implied_speed_knots"] > 1000
    ident = anomalies("identity_change")
    assert ident[0][2]["before"]["value"] == "CARGO ONE" and ident[0][2]["after"]["value"] == "CARGO 1"
    snap = sql("SELECT metrics FROM analytics_snapshots WHERE mmsi = %s AND \"window\" = '24h'", C1)[0][0]
    assert len(snap["port_calls"]) == 2 and snap["cleaning"]["input"] >= 141

    await w.job_pairs(conn)
    await w.job_rendezvous(conn)
    assert sorted(r[0] for r in anomalies("rendezvous")) == [T1, T2]
    col = anomalies("collision_risk")
    assert sorted(r[0] for r in col) == [K1, K2] and col[0][1] == "high"

    # Ongoing silence: refused without a sufficient cargo baseline, flagged once one exists.
    await w.run_job(conn, "dark", w.job_dark)
    assert anomalies("ais_gap") == []
    run = sql("SELECT suppressed FROM analytics_runs WHERE job = 'dark' ORDER BY id DESC LIMIT 1")[0][0]
    assert any("insufficient sample" in k or "no report_interval_s" in k for k in run)
    sql("""INSERT INTO baselines (metric, vessel_class, area, n, vessels, p50, p90, p95, p99, p999, mean,
               window_days, computed_at, method)
           VALUES ('report_interval_s', 'cargo', 'all', 5000, 200, 60, 120, 180, 600, 900, 80, 7, now(), 'test')
           ON CONFLICT (metric, vessel_class, area) DO UPDATE SET n = 5000, vessels = 200, p99 = 600""")
    w.baselines = await type(w.baselines).load(conn)
    await w.job_dark(conn)
    dark = anomalies("ais_gap")
    assert [r[0] for r in dark] == [D1]
    ev = dark[0][2]
    assert ev["ongoing"] is True and ev["coverage_vessels_nearby"] >= 2 and ev["baseline"]["n"] == 5000

    await w.job_zones(conn)
    zone = anomalies("zone_alert")
    assert [r[0] for r in zone] == [Z1] and zone[0][1] == "medium"

    # Idempotent: a full re-scan creates nothing new.
    before = sql("SELECT count(*) FROM anomalies")[0][0]
    w.vessel_mark = None
    w.zone_mark = None
    for job in (w.job_vessels, w.job_pairs, w.job_rendezvous, w.job_dark, w.job_zones):
        log = await job(conn)
        assert not {k: v for k, v in log.created.items() if k not in ("port_calls", "voyages")}, (job, log.created)
    assert sql("SELECT count(*) FROM anomalies")[0][0] == before
    assert sql("SELECT count(*) FROM anomalies WHERE evidence = '{}'::jsonb OR method IS NULL")[0][0] == 0


@pytest_asyncio.fixture
async def api(scenario: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    from services.api.v1.app import create_app
    from services.api.v1.auth import hash_password
    from services.api.v1.config import get_api_settings
    from services.api.v1.db import close_pool, open_pool

    assert DSN
    for k, v in {"DATABASE_URL": DSN, "AUTH_MODE": "enabled", "JWT_SECRET": "w" * 40, "API_TOKEN": SERVICE,
                 "ENVIRONMENT": "test", "REALTIME_FEED": "false"}.items():
        monkeypatch.setenv(k, v)
    get_api_settings.cache_clear()
    sql("INSERT INTO api_users (username, password_hash, role) VALUES ('ana', %s, 'analyst') ON CONFLICT DO NOTHING",
        hash_password("analyst-password-1"))
    await open_pool()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        yield c
    await close_pool()
    get_api_settings.cache_clear()


@pytest.mark.asyncio
async def test_phase6_api(api: httpx.AsyncClient, worker: tuple[AnalyticsWorker, Any]) -> None:
    w, conn = worker
    await w.run(once=True)
    h = {"Authorization": f"Bearer {SERVICE}"}
    voy = (await api.get(f"/api/v1/vessels/{C1}/voyages", headers=h)).json()["data"]
    assert voy[0]["origin_port"]["name"] == "Alpha" and voy[0]["destination_port"]["name"] == "Bravo"
    calls = (await api.get(f"/api/v1/vessels/{C1}/port-calls", headers=h)).json()["data"]
    assert [c["port"]["name"] for c in calls] == ["Bravo", "Alpha"]
    st = (await api.get("/api/v1/analytics/status", headers=h)).json()["data"]
    assert st["worker_status"] == "ok" and {r["job"] for r in st["last_runs"]} >= {"vessels", "pairs", "baselines"}
    bl = (await api.get("/api/v1/analytics/baselines", headers=h, params={"metric": "sog_underway_knots"})).json()
    assert bl["data"] and all(b["usable"] is False for b in bl["data"])  # tiny fixture: below minimum
    a = (await api.get(f"/api/v1/vessels/{C1}/analytics", headers=h)).json()["data"]
    assert [s["kind"] for s in a["stops"]] == ["moored", "moored"] and a["stops"][0]["basis"]
    assert a["voyages"] and a["cleaning"]["method"]

    tok = (await api.post("/api/v1/auth/token", json={"username": "ana", "password": "analyst-password-1"})).json()
    aid = (await api.get("/api/v1/anomalies", headers=h, params={"type": "position_jump"})).json()["data"][0]["id"]
    r = await api.post(f"/api/v1/anomalies/{aid}/status", json={"status": "dismissed", "note": "GPS glitch"},
                       headers={"Authorization": f"Bearer {tok['access_token']}"})
    body = r.json()["data"]
    assert body["status"] == "dismissed" and body["status_by"] == "ana" and body["status_note"] == "GPS glitch"
    audit = sql("SELECT details FROM audit_log WHERE action = 'anomaly.status' ORDER BY id DESC LIMIT 1")[0][0]
    assert audit == {"status": "dismissed", "note": "GPS glitch"}
    # Triage survives re-detection (the worker refreshes evidence, not status).
    await w.job_vessels(conn)
    assert sql("SELECT status FROM anomalies WHERE id = %s", aid)[0][0] == "dismissed"
    assert json.dumps(body["evidence"])


@pytest.mark.asyncio
async def test_ingestion_outage_is_not_blamed_on_vessels(scenario: dict[str, Any]) -> None:
    """Regression: our own downtime (nothing received from anyone) must not become 'AIS gap' findings."""
    assert DSN
    sql("TRUNCATE vessel_positions, vessel_latest, anomalies, analytics_runs CASCADE")
    sql("""INSERT INTO baselines (metric, vessel_class, area, n, vessels, p50, p90, p95, p99, p999, mean,
               window_days, computed_at, method)
           VALUES ('report_interval_s', 'cargo', 'all', 5000, 200, 60, 120, 180, 600, 900, 80, 7, now(), 'test')
           ON CONFLICT (metric, vessel_class, area) DO UPDATE SET n = 5000, vessels = 200, p99 = 600""")
    now = sql("SELECT date_trunc('second', now())")[0][0]
    # Everyone reports until 5 h ago, nothing at all for 4 h (outage), then only the neighbours resume.
    for i, m in enumerate((K1, K2, D1)):
        before = [(now - timedelta(minutes=300 + k), 50.3, -2.5 + i * 0.01, 10.0, 0.0, 0, False) for k in range(20)]
        after = [(now - timedelta(minutes=60 - k), 50.3, -2.5 + i * 0.01, 10.0, 0.0, 0, False) for k in range(60)]
        track(m, before + (after if m != D1 else []))
    w = AnalyticsWorker(WorkerSettings(database_url=DSN, regions_file=str(ROOT / "config" / "regions.yaml")))
    conn = await w.conn()
    try:
        await w.refresh_context(conn)
        assert any((b - a).total_seconds() > 3 * 3600 for a, b in w.outages)
        w.baselines = await type(w.baselines).load(conn)
        await w.run_job(conn, "vessels", w.job_vessels)  # K1/K2 have a closed 4 h gap spanning the outage
        await w.run_job(conn, "dark", w.job_dark)         # D1 silent since before the outage
    finally:
        await conn.close()
    dark = anomalies("ais_gap")
    # K1/K2's gaps overlap the outage: suppressed. D1 is counted only from reception resuming (60 min)
    # -> 60 min > 30 min threshold, so it is flagged, with the counting start stated in the evidence.
    assert [r[0] for r in dark] == [D1]
    ev = dark[0][2]
    assert ev["silence_counted_from"] and "outage" in ev["note"] and ev["duration_s"] <= 3700
    runs = sql("SELECT suppressed FROM analytics_runs WHERE job = 'vessels' ORDER BY id DESC LIMIT 1")[0][0]
    assert any("ingestion outage" in k for k in runs)
