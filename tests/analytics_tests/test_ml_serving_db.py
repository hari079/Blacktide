"""Phase 7 serving path (worker ml job + API) with tiny models in a temporary registry."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd
import psycopg
import pytest
import pytest_asyncio

from analytics.geo import destination
from models import registry, serving
from models.anomaly import train_anomaly
from models.data import FEATURES
from models.lanes import train_lanes
from models.similarity import build_index

DSN = os.environ.get("INGEST_TEST_DATABASE_URL")
ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")
V = 232600001
QUIET = 232600002
SERVICE = "ml-test-token"


def sql(q: str, *args: Any) -> list[tuple[Any, ...]]:
    assert DSN
    with psycopg.connect(DSN, autocommit=True) as conn:
        cur = conn.execute(q, args or None)
        return cur.fetchall() if cur.description else []


def card(name: str) -> registry.ModelCard:
    return registry.ModelCard(name=name, version="v1", task="t", algorithm="tiny test model", created_at="now",
                              features=["f"], data={}, metrics={"model": {"fde_30min_nm": 0.5}},
                              baseline={"name": "b"}, gate=registry.Gate("x", "test", 1, 2, True))


@pytest.fixture(scope="module")
def tiny_registry(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    mp = pytest.MonkeyPatch()
    root = tmp_path_factory.mktemp("reg")
    mp.setattr(registry, "ARTIFACTS", root / "models")
    mp.setattr(registry, "CARD_DOCS", root / "cards")
    serving._load.cache_clear()
    rng = np.random.default_rng(0)
    X = rng.normal(size=(600, len(FEATURES))).astype(np.float32)

    def save(name: str, obj: Any = None, files: dict[str, Any] | None = None) -> None:
        d = registry.model_dir(name, "v1")
        d.mkdir(parents=True, exist_ok=True)
        if obj is not None:
            obj.save(d)
        for fn, content in (files or {}).items():
            (d / fn).write_text(json.dumps(content), encoding="utf-8")
        registry.save_card(card(name))
        registry.promote(name, "v1")

    am = train_anomaly(X[:400], X[400:], FEATURES)
    am.threshold = -1e9  # every window alerts, so the ml_anomaly path is exercised
    save("anomaly_iforest", am)
    meta = pd.DataFrame({"mmsi": np.arange(600) + 1, "vessel_class": "cargo", "source": "dma:2026-10-30",
                         "start": pd.Timestamp("2026-10-30", tz="UTC"), "end": pd.Timestamp("2026-10-30", tz="UTC"),
                         "lat": 56.0, "lon": 11.0})
    sim = build_index(X, rng.normal(size=(600, 24)).astype(np.float32) * 0.1, meta, X)
    sim.calib_rarity["cargo"] = np.linspace(0, 3, 1001)
    save("similarity_hnsw", sim)
    lat = np.r_[np.linspace(50.0, 50.3, 500)]
    lm = train_lanes(lat, np.full(500, -2.0), np.zeros(500), np.full(500, "cargo"),
                     (lat[::5], np.full(100, -2.0), np.zeros(100)), min_cluster_size=20)
    save("lanes_live", lm, {"lanes.geojson": lm.geojson()})
    save("trajectory_kalman", None, {"params.json": {"q": 1e-4, "r": 1e-2},
                                     "calib_err_quantiles.json": {str(h): [0.1, 0.3] for h in (5, 15, 30, 60)}})
    save("risk_fusion", None, {"thresholds.json": {"warning": 0.4, "critical": 0.75}})
    yield
    serving._load.cache_clear()
    mp.undo()


@pytest.fixture(scope="module")
def seeded() -> None:
    assert DSN
    subprocess.run([sys.executable, "-m", "alembic", "-x", f"url={DSN}", "upgrade", "head"],
                   cwd=ROOT, check=True, capture_output=True)
    sql("TRUNCATE vessel_positions, vessel_latest, vessels, anomalies, risk_scores, risk_history, ports, "
        "analytics_runs, api_users CASCADE")
    now = sql("SELECT now()")[0][0]
    for m in (V, QUIET):
        sql("INSERT INTO vessels (mmsi, name, vessel_class, length_m, first_seen, last_seen) "
            "VALUES (%s, 'ML TEST', 'cargo', 150, %s, %s)", m, now - timedelta(hours=1), now)
    rows = []
    for i in range(40):  # 40 min northbound at 10 kn, 1 fix/min, on the learned lane
        t = now - timedelta(minutes=40 - i)
        la, lo = destination(50.0, -2.0, 0, 10 * i / 60)
        rows.append((V, t, t, la, lo, lo, la, 10.0, 0.0))
    t = now - timedelta(minutes=2)
    rows.append((QUIET, t, t, 50.5, -2.0, -2.0, 50.5, 5.0, 0.0))  # only one fix: cannot be scored by models
    with psycopg.connect(DSN, autocommit=True) as conn, conn.cursor() as cur:
        cur.executemany("""INSERT INTO vessel_positions (mmsi, event_time, received_at, lat, lon, geom, sog_knots,
                               cog_degrees, msg_type, region, source)
                           VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s, %s,
                                   'PositionReport', 'english_channel', 'aisstream')""", rows)
        conn.execute("""INSERT INTO vessel_latest (mmsi, event_time, received_at, geom, lat, lon, sog_knots,
                            cog_degrees, region, source, updated_at)
                        SELECT DISTINCT ON (mmsi) mmsi, event_time, received_at, geom::geometry, lat, lon, sog_knots,
                               cog_degrees, region, source, now()
                        FROM vessel_positions ORDER BY mmsi, event_time DESC""")
        conn.execute("""INSERT INTO anomalies (mmsi, type, severity, window_start, window_end, evidence, method)
                        VALUES (%s, 'position_jump', 'high', now(), now(), '{"x": 1}', 'rule.test')""", (QUIET,))


@pytest.mark.asyncio
async def test_worker_ml_job(tiny_registry: None, seeded: None) -> None:
    from analytics.worker import AnalyticsWorker, WorkerSettings

    assert DSN
    w = AnalyticsWorker(WorkerSettings(database_url=DSN, regions_file=str(ROOT / "config" / "regions.yaml")))
    conn = await w.conn()
    try:
        log = await w.job_ml(conn)
    finally:
        await conn.close()
    assert log.vessels == 2
    rows = {r[0]: r for r in sql("SELECT mmsi, level, risk_score, contributions, model_versions FROM risk_scores")}
    contrib = {c["signal"]: c for c in rows[V][3]}
    assert contrib["ml_anomaly"]["available"] and contrib["lane_deviation"]["available"]
    assert contrib["lane_deviation"]["evidence"]["model"] == "lanes_live"
    assert contrib["behavioural_rarity"]["available"]
    assert set(rows[V][4]) >= {"anomaly_iforest", "lanes_live", "similarity_hnsw", "risk_fusion"}
    # The quiet vessel: rules only (a high-severity jump) and the models say why they abstained.
    q = {c["signal"]: c for c in rows[QUIET][3]}
    # one open high-severity rule anomaly alone: 1 - (1 - 1.0 * 0.9) = 0.9 -> CRITICAL
    assert rows[QUIET][1] == "CRITICAL" and q["rules"]["available"] and q["rules"]["value"] == 0.9
    assert q["ml_anomaly"]["available"] is False and "positions" in q["ml_anomaly"]["reason"]
    ml = sql("SELECT evidence FROM anomalies WHERE type = 'ml_anomaly' AND mmsi = %s", V)
    assert ml and ml[0][0]["model"]["version"] == "v1" and "summary" in ml[0][0]


@pytest_asyncio.fixture
async def api(tiny_registry: None, seeded: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    from services.api.v1.app import create_app
    from services.api.v1.config import get_api_settings
    from services.api.v1.db import close_pool, open_pool

    assert DSN
    for k, v in {"DATABASE_URL": DSN, "AUTH_MODE": "enabled", "JWT_SECRET": "m" * 40, "API_TOKEN": SERVICE,
                 "ENVIRONMENT": "test", "REALTIME_FEED": "false"}.items():
        monkeypatch.setenv(k, v)
    get_api_settings.cache_clear()
    await open_pool()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t") as c:
        yield c
    await close_pool()
    get_api_settings.cache_clear()


@pytest.mark.asyncio
async def test_ml_endpoints(api: httpx.AsyncClient) -> None:
    h = {"Authorization": f"Bearer {SERVICE}"}
    sim = (await api.get(f"/api/v1/vessels/{V}/similar", headers=h)).json()
    assert sim["data"]["available"] and len(sim["data"]["neighbours"]) == 10
    assert sim["data"]["neighbours"][0]["source"] == "dma:2026-10-30" and sim["data"]["cohort"] == "cargo"
    quiet = (await api.get(f"/api/v1/vessels/{QUIET}/similar", headers=h)).json()["data"]
    assert quiet["available"] is False and quiet["reason"]

    risk = (await api.get(f"/api/v1/vessels/{V}/risk", headers=h)).json()["data"]
    assert risk["available"] and risk["level"] in ("NOMINAL", "WARNING", "CRITICAL") and risk["history_24h"]
    prof = (await api.get(f"/api/v1/vessels/{V}", headers=h)).json()["data"]["risk"]
    assert prof["status"] == "computed" and prof["risk_score"] == risk["risk_score"]

    p = (await api.get(f"/api/v1/vessels/{V}/predict", headers=h, params={"method": "kalman"})).json()
    assert p["data"]["method"].startswith("trajectory_kalman@") and len(p["data"]["points"]) == 4
    assert p["data"]["points"][-1]["lat"] > p["data"]["from_fix"]["lat"]  # northbound
    auto = (await api.get(f"/api/v1/vessels/{V}/predict", headers=h)).json()["data"]
    assert auto["method"].startswith("trajectory_kalman@")  # only promoted predictor
    lstm = (await api.get(f"/api/v1/vessels/{V}/predict", headers=h, params={"method": "lstm"})).json()
    assert lstm["data"]["method"].startswith("dead_reckoning") and "fell back" in lstm["meta"]["notes"][0]

    models = (await api.get("/api/v1/models", headers=h)).json()["data"]
    assert {m["name"] for m in models} >= {"anomaly_iforest", "lanes_live", "trajectory_kalman"}
    assert all(m["is_promoted"] for m in models)
    lanes = (await api.get("/api/v1/fleet/lanes", headers=h)).json()
    assert lanes["data"]["type"] == "FeatureCollection"
    assert (await api.get("/api/v1/fleet/lanes", headers=h, params={"model": "lanes_dma"})).status_code == 404
