"""Contract + auth tests for ``/api/v1`` against a real database.

Every endpoint declares a pydantic ``response_model``; FastAPI validates each
response against it, so a 200 here means the payload matches the published contract.
Needs ``INGEST_TEST_DATABASE_URL`` (a throwaway, migrated database).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import pytest_asyncio

from analytics.geo import destination

DSN = os.environ.get("INGEST_TEST_DATABASE_URL")
ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")

A, B, M = 232000101, 232000102, 232000103
JWT = "test-secret-" + "x" * 40
SERVICE = "service-token-for-tests"


def _seed() -> dict[str, Any]:
    assert DSN
    subprocess.run([sys.executable, "-m", "alembic", "-x", f"url={DSN}", "upgrade", "head"],
                   cwd=ROOT, check=True, capture_output=True)
    now = datetime.now(UTC).replace(microsecond=0)
    from services.api.v1.auth import hash_password

    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute("TRUNCATE vessel_positions, vessel_latest, vessels, vessel_static_history, anomalies, "
                     "ports, zones, analytics_snapshots, api_users, vessel_photos, ingestion_status CASCADE")
        for mmsi, name, cls, code, imo in ((A, "TEST ALPHA", "cargo", 70, 9074729),
                                           (B, "TEST BRAVO", "tanker", 80, None),
                                           (M, "HMS TESTER", "military", 35, None)):
            conn.execute("""
                INSERT INTO vessels (mmsi, imo, name, call_sign, ship_type_code, ship_type_label, vessel_class,
                    flag_iso2, flag_country, flag_mid, station_kind, length_m, beam_m, draught_m, destination,
                    first_seen, last_seen, information_level)
                VALUES (%s, %s, %s, 'MXYZ1', %s, 'x', %s, 'GB', 'United Kingdom', 232, 'ship', 100, 20, 6.5,
                        'SOUTHAMPTON', %s, %s, %s)""",
                (mmsi, imo, name, code, cls, now - timedelta(hours=3), now,
                 "limited" if cls == "military" else "standard"))
        # A and B sail east together for 60 min, then drift together at 0.3 kn for 40 min (rendezvous).
        rows = []
        for mmsi, dlat in ((A, 0.0), (B, 0.002)):
            for i in range(100):
                t = now - timedelta(minutes=100 - i)
                moving = i < 60
                lat, lon = destination(50.0 + dlat, -1.5, 90, 10 * min(i, 60) / 60)
                rows.append((mmsi, t, t, lat, lon, 10.0 if moving else 0.3, 90.0, 0 if moving else 1))
        with conn.cursor() as cur:
            cur.executemany("""
                INSERT INTO vessel_positions (mmsi, event_time, received_at, lat, lon, geom, sog_knots, cog_degrees,
                    nav_status, msg_type, source)
                VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s, %s, %s,
                        'PositionReport', 'aisstream')""",
                [(m, t, r, la, lo, lo, la, s, c, n) for (m, t, r, la, lo, s, c, n) in rows])
        conn.execute("""
            INSERT INTO vessel_latest (mmsi, event_time, received_at, geom, lat, lon, sog_knots, cog_degrees,
                nav_status, msg_type, region, vessel_type, source, updated_at)
            SELECT DISTINCT ON (mmsi) mmsi, event_time, received_at, geom::geometry, lat, lon, sog_knots,
                cog_degrees, nav_status, msg_type, 'english_channel', NULL, source, now()
            FROM vessel_positions ORDER BY mmsi, event_time DESC""")
        conn.execute("""INSERT INTO vessel_static_history (mmsi, observed_at, received_at, msg_type, name, destination)
                        VALUES (%s, %s, %s, 'ShipStaticData', 'TEST ALPHA', 'LE HAVRE'),
                               (%s, %s, %s, 'ShipStaticData', 'TEST ALPHA', 'SOUTHAMPTON')""",
                     (A, now - timedelta(hours=2), now - timedelta(hours=2), A, now - timedelta(hours=1),
                      now - timedelta(hours=1)))
        # Port polygon around the drift area at the end of the track.
        end_lat, end_lon = destination(50.0, -1.5, 90, 10)
        port = conn.execute("""
            INSERT INTO ports (name, country, geom, center, source, source_ref, license)
            VALUES ('Testport', 'GB', ST_Multi(ST_Buffer(ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, 2000)::geometry)::geography,
                    ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, 'test', 'fixture', 'n/a') RETURNING id""",
            (end_lon, end_lat, end_lon, end_lat)).fetchone()
        anomaly = conn.execute("""
            INSERT INTO anomalies (mmsi, type, severity, score, window_start, window_end, evidence, method, geom)
            VALUES (%s, 'suspect_jump', 'medium', 0.6, %s, %s, %s, 'rule.test', ST_SetSRID(ST_MakePoint(-1.5, 50), 4326)::geography)
            RETURNING id""", (A, now - timedelta(hours=1), now, json.dumps({"fixes": [{"t": now.isoformat()}]}))).fetchone()
        conn.execute("INSERT INTO api_users (username, password_hash, role) VALUES ('viewer1', %s, 'viewer'), "
                     "('analyst1', %s, 'analyst'), ('gone', %s, 'admin')",
                     (hash_password("viewer-password-123"), hash_password("analyst-password-123"),
                      hash_password("gone-password-12345")))
        conn.execute("UPDATE api_users SET disabled = true WHERE username = 'gone'")
    assert port and anomaly
    return {"port_id": port[0], "anomaly_id": anomaly[0], "now": now}


@pytest.fixture(scope="module")
def seeded() -> dict[str, Any]:
    return _seed()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from services.api.v1.config import get_api_settings

    assert DSN
    monkeypatch.setenv("DATABASE_URL", DSN)
    monkeypatch.setenv("AUTH_MODE", "enabled")
    monkeypatch.setenv("JWT_SECRET", JWT)
    monkeypatch.setenv("API_TOKEN", SERVICE)
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.setenv("CORS_ORIGINS", "https://bolt.example")
    get_api_settings.cache_clear()
    yield
    get_api_settings.cache_clear()


@pytest_asyncio.fixture
async def client(env: None, seeded: dict[str, Any]) -> AsyncIterator[httpx.AsyncClient]:
    from services.api.v1.app import create_app
    from services.api.v1.db import close_pool, open_pool

    await open_pool()
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test") as c:
        yield c
    await close_pool()


def svc() -> dict[str, str]:
    return {"Authorization": f"Bearer {SERVICE}"}


async def _login(c: httpx.AsyncClient, user: str, pw: str) -> dict[str, Any]:
    r = await c.post("/api/v1/auth/token", json={"username": user, "password": pw})
    assert r.status_code == 200, r.text
    return dict(r.json())


# -- auth -------------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_auth_required_and_login_flow(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/vessels")
    assert r.status_code == 401 and r.json()["error"] == "unauthorized"
    assert (await client.get("/api/v1/vessels", headers={"Authorization": "Bearer nope"})).status_code == 401
    bad = await client.post("/api/v1/auth/token", json={"username": "viewer1", "password": "wrong"})
    assert bad.status_code == 401
    assert (await client.post("/api/v1/auth/token",
                              json={"username": "gone", "password": "gone-password-12345"})).status_code == 401
    tokens = await _login(client, "viewer1", "viewer-password-123")
    assert tokens["role"] == "viewer"
    hdr = {"Authorization": f"Bearer {tokens['access_token']}"}
    me = (await client.get("/api/v1/auth/me", headers=hdr)).json()
    assert me == {"subject": "viewer1", "role": "viewer", "auth": "jwt"}
    # refresh token cannot be used as an access token, but can be exchanged
    assert (await client.get("/api/v1/vessels",
                             headers={"Authorization": f"Bearer {tokens['refresh_token']}"})).status_code == 401
    r = await client.post("/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert r.status_code == 200 and r.json()["access_token"]


@pytest.mark.asyncio
async def test_roles(client: httpx.AsyncClient) -> None:
    zone = {"name": "Box", "geometry": {"type": "Polygon", "coordinates": [[[-1.6, 49.9], [-1.4, 49.9],
                                                                          [-1.4, 50.1], [-1.6, 50.1], [-1.6, 49.9]]]}}
    viewer = await _login(client, "viewer1", "viewer-password-123")
    r = await client.post("/api/v1/zones", json=zone, headers={"Authorization": f"Bearer {viewer['access_token']}"})
    assert r.status_code == 403
    analyst = await _login(client, "analyst1", "analyst-password-123")
    hdr = {"Authorization": f"Bearer {analyst['access_token']}"}
    assert (await client.post("/api/v1/zones", json={**zone, "kind": "eez"}, headers=hdr)).status_code == 403
    r = await client.post("/api/v1/zones", json=zone, headers=hdr)
    assert r.status_code == 201
    assert r.json()["data"]["created_by"] == "analyst1"
    zid = r.json()["data"]["id"]
    events = (await client.get(f"/api/v1/zones/{zid}/events", headers=hdr)).json()["data"]
    # Both A and B start inside the box (lon -1.5) and sail east out of it: one exit each.
    assert sorted((e["mmsi"], e["type"]) for e in events) == [(A, "exit"), (B, "exit")]
    assert all(e["before"]["lon"] < -1.4 <= e["after"]["lon"] for e in events)


@pytest.mark.asyncio
async def test_rate_limit(client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch) -> None:
    from services.api.v1.config import get_api_settings

    monkeypatch.setenv("RATE_LIMIT_BURST", "3")
    monkeypatch.setenv("RATE_LIMIT_PER_S", "0.01")
    get_api_settings.cache_clear()
    codes = [(await client.get("/api/v1/auth/me", headers=svc())).status_code for _ in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3:] == [429, 429]
    r = await client.get("/api/v1/auth/me", headers=svc())
    assert r.headers.get("retry-after")


@pytest.mark.asyncio
async def test_cors_preflight(client: httpx.AsyncClient) -> None:
    r = await client.options("/api/v1/vessels", headers={
        "Origin": "https://bolt.example", "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization"})
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == "https://bolt.example"
    r = await client.options("/api/v1/vessels", headers={
        "Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in r.headers


# -- vessels ----------------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_list_filters_and_cursor(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/vessels", headers=svc(), params={"limit": 1, "sort": "mmsi"})
    body = r.json()
    assert r.status_code == 200 and [v["mmsi"] for v in body["data"]] == [A]
    assert body["meta"]["source"] == "aisstream" and body["next_cursor"]
    r2 = (await client.get("/api/v1/vessels", headers=svc(),
                           params={"limit": 1, "sort": "mmsi", "cursor": body["next_cursor"]})).json()
    assert [v["mmsi"] for v in r2["data"]] == [B] and r2["next_cursor"] is None
    tankers = (await client.get("/api/v1/vessels", headers=svc(), params={"class": "tanker"})).json()["data"]
    assert [v["mmsi"] for v in tankers] == [B]
    assert (await client.get("/api/v1/vessels", headers=svc(), params={"q": "alpha"})).json()["data"][0]["mmsi"] == A
    assert (await client.get("/api/v1/vessels", headers=svc(), params={"bbox": "10,10,11,11"})).json()["data"] == []
    with_anom = (await client.get("/api/v1/vessels", headers=svc(), params={"has_anomaly": True})).json()["data"]
    assert [v["mmsi"] for v in with_anom] == [A] and with_anom[0]["has_open_anomaly"]
    assert (await client.get("/api/v1/vessels", headers=svc(), params={"bbox": "1,2"})).status_code == 422


@pytest.mark.asyncio
async def test_profile(client: httpx.AsyncClient) -> None:
    body = (await client.get(f"/api/v1/vessels/{A}", headers=svc())).json()
    d = body["data"]
    assert d["identity"]["name"] == "TEST ALPHA" and d["identity"]["flag"]["iso2"] == "GB"
    assert d["photo"]["is_placeholder"] and d["photo"]["url"].endswith("/silhouettes/cargo.svg")
    assert d["risk"]["open_anomalies"] == 1 and d["risk"]["risk_score"] is None
    assert d["data_quality"]["fixes_last_24h"] == 100 and 0 <= d["data_quality"]["score"] <= 1
    assert "Photo is an illustrative silhouette" in " ".join(body["meta"]["notes"])
    mil = (await client.get(f"/api/v1/vessels/{M}", headers=svc())).json()
    assert mil["data"]["information_level"] == "limited" and mil["data"]["position"] is None
    assert mil["data"]["photo"]["url"].endswith("/naval.svg")
    assert (await client.get("/api/v1/vessels/999999999", headers=svc())).status_code == 404


@pytest.mark.asyncio
async def test_track_and_history(client: httpx.AsyncClient) -> None:
    t = (await client.get(f"/api/v1/vessels/{A}/track", headers=svc())).json()["data"]
    assert t["geometry"]["type"] == "LineString"
    assert len(t["geometry"]["coordinates"]) == len(t["properties"]["points"]) == t["properties"]["returned_points"]
    assert t["properties"]["original_points"] == 100 and t["properties"]["returned_points"] < 100
    raw = (await client.get(f"/api/v1/vessels/{A}/track", headers=svc(), params={"simplify": False})).json()["data"]
    assert raw["properties"]["returned_points"] == 100
    # each simplified segment reports the longest real silence inside it, never less than the raw gaps it spans
    assert t["properties"]["points"][0]["gap_before_s"] is None and raw["properties"]["points"][0]["gap_before_s"] is None
    assert max(p["gap_before_s"] for p in t["properties"]["points"][1:]) == max(
        p["gap_before_s"] for p in raw["properties"]["points"][1:])
    page = (await client.get(f"/api/v1/vessels/{A}/history", headers=svc(), params={"limit": 60})).json()
    nxt = (await client.get(f"/api/v1/vessels/{A}/history", headers=svc(),
                            params={"limit": 60, "cursor": page["next_cursor"]})).json()
    times = [p["event_time"] for p in page["data"] + nxt["data"]]
    assert len(times) == 100 == len(set(times)) and times == sorted(times, reverse=True)
    sh = (await client.get(f"/api/v1/vessels/{A}/static-history", headers=svc())).json()["data"]
    assert sh[0]["destination"] == "SOUTHAMPTON" and sh[0]["changed_fields"] == ["destination"]
    bad = await client.get(f"/api/v1/vessels/{A}/track", headers=svc(),
                           params={"from": "2026-01-01T00:00:00Z", "to": "2026-06-01T00:00:00Z"})
    assert bad.status_code == 422


@pytest.mark.asyncio
async def test_analytics(client: httpx.AsyncClient, seeded: dict[str, Any]) -> None:
    body = (await client.get(f"/api/v1/vessels/{A}/analytics", headers=svc(), params={"refresh": True})).json()
    d = body["data"]
    assert body["meta"]["source"] == "derived" and body["meta"]["method"] == "aquatrace.trajectory.v1"
    assert d["distance_nm"] == pytest.approx(10, rel=0.03)
    assert d["max_speed_knots"] == 10.0
    assert len(d["stops"]) == 1 and d["stops"][0]["kind"] == "at_anchor"
    assert d["port_calls"][0]["port"]["name"] == "Testport"
    assert d["destination_changes"][0]["to_destination"] == "SOUTHAMPTON"
    cached = (await client.get(f"/api/v1/vessels/{A}/analytics", headers=svc())).json()
    assert "cached" in cached["meta"]["notes"][0]


@pytest.mark.asyncio
async def test_predict(client: httpx.AsyncClient) -> None:
    d = (await client.get(f"/api/v1/vessels/{A}/predict", headers=svc(),
                          params={"horizon_minutes": 30, "method": "dead_reckoning"})).json()["data"]
    assert d["available"] and d["method"].startswith("dead_reckoning") and d["points"]
    # auto picks a promoted model when one exists in the local registry, else dead reckoning
    auto = (await client.get(f"/api/v1/vessels/{A}/predict", headers=svc())).json()["data"]
    assert auto["available"] and auto["points"]
    mil = (await client.get(f"/api/v1/vessels/{M}/predict", headers=svc(),
                            params={"method": "dead_reckoning"})).json()["data"]
    assert mil["available"] is False and "no position" in mil["reason"]


@pytest.mark.asyncio
async def test_compare_detects_rendezvous_outside_port_only(client: httpx.AsyncClient) -> None:
    d = (await client.get("/api/v1/vessels/compare", headers=svc(),
                          params=[("mmsi", A), ("mmsi", B), ("window", "6h")])).json()["data"]
    assert [v["mmsi"] for v in d["vessels"]] == [A, B]
    assert set(d["speed"]["series"]) == {str(A), str(B)}
    pair = d["pairs"][0]
    assert pair["closest_approach"]["distance_nm"] == pytest.approx(0.12, abs=0.02)
    assert pair["encounters"] and pair["encounters"][-1]["in_port"]["name"] == "Testport"
    # They drift together inside Testport, so this is NOT reported as ship-to-ship rendezvous.
    assert pair["rendezvous"] == []
    assert pair["cpa_now"] is not None
    assert (await client.get("/api/v1/vessels/compare", headers=svc(), params={"mmsi": A})).status_code == 422


# -- fleet / places / feed ----------------------------------------------------------------------
@pytest.mark.asyncio
async def test_fleet(client: httpx.AsyncClient) -> None:
    s = (await client.get("/api/v1/fleet/summary", headers=svc(), params={"window": "6h"})).json()["data"]
    assert s["active_vessels"] == 2 and s["positions"] == 200
    assert s["class_breakdown"] == {"cargo": 1, "tanker": 1}
    assert s["anomaly_counts"] == {"suspect_jump": 1}
    d = (await client.get("/api/v1/fleet/density", headers=svc(), params={"window": "6h"})).json()
    assert d["data"]["type"] == "FeatureCollection" and d["meta"]["source"] == "derived"


@pytest.mark.asyncio
async def test_ports(client: httpx.AsyncClient, seeded: dict[str, Any]) -> None:
    pid = seeded["port_id"]
    lst = (await client.get("/api/v1/ports", headers=svc(), params={"q": "testp"})).json()["data"]
    assert [p["id"] for p in lst] == [pid]
    act = (await client.get(f"/api/v1/ports/{pid}/activity", headers=svc())).json()["data"]
    assert {v["mmsi"] for v in act["vessels_inside_now"]} == {A, B}
    assert act["congestion"] == 2 and act["arrivals"] == 2 and act["departures"] == 0
    assert (await client.get("/api/v1/ports/999999/activity", headers=svc())).status_code == 404


@pytest.mark.asyncio
async def test_anomalies_and_search(client: httpx.AsyncClient, seeded: dict[str, Any]) -> None:
    feed = (await client.get("/api/v1/anomalies", headers=svc(), params={"severity": "medium"})).json()
    assert [a["id"] for a in feed["data"]] == [seeded["anomaly_id"]]
    assert feed["data"][0]["evidence"]["fixes"]
    one = await client.get(f"/api/v1/anomalies/{seeded['anomaly_id']}", headers=svc())
    assert one.status_code == 200
    hits = (await client.get("/api/v1/search", headers=svc(), params={"q": "BRAVO"})).json()["data"]
    assert hits[0]["id"] == B and hits[0]["matched_field"] == "name"
    by_imo = (await client.get("/api/v1/search", headers=svc(), params={"q": "9074729"})).json()["data"]
    assert by_imo[0]["id"] == A and by_imo[0]["matched_field"] == "imo"
    ports = (await client.get("/api/v1/search", headers=svc(), params={"q": "Testport"})).json()["data"]
    assert any(h["kind"] == "port" for h in ports)


@pytest.mark.asyncio
async def test_planned_endpoints_are_honest(client: httpx.AsyncClient) -> None:
    # Phase 7 implemented /similar: it answers 200 either with neighbours or with available=false + reason.
    r = await client.get(f"/api/v1/vessels/{A}/similar", headers=svc())
    body = r.json()["data"]
    assert r.status_code == 200 and (body["available"] or body["reason"])
    # Phase 8 implemented investigations: an empty request is a validation error, not a stub.
    r = await client.post("/api/v1/investigations", headers=svc(), json={})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_assets_public_and_safe(client: httpx.AsyncClient) -> None:
    r = await client.get("/api/v1/assets/silhouettes/tanker.svg")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg")
    assert (await client.get("/api/v1/assets/silhouettes/nope.svg")).status_code == 404
    assert (await client.get("/api/v1/assets/photos/..%2F..%2Fpyproject.toml")).status_code == 404


def test_openapi_contract_complete(env: None) -> None:
    """Every v1 route has a typed response model, and the export is up to date."""
    from services.api.v1.app import create_app

    spec = create_app().openapi()
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            if "/assets/" in path or path.endswith("/export"):
                continue  # file downloads (images, PDF/JSON attachments)
            ok = next((op["responses"][c] for c in ("200", "201", "202", "501") if c in op["responses"]), None)
            assert ok and ok.get("content", {}).get("application/json", {}).get("schema"), (method, path)
    exported = ROOT / "contracts" / "openapi.json"
    if exported.exists():
        assert json.loads(exported.read_text(encoding="utf-8"))["paths"].keys() == spec["paths"].keys(), \
            "contracts/openapi.json is stale: run python -m scripts.export_contracts"


@pytest.mark.asyncio
async def test_search_ranks_exact_port_first(client: httpx.AsyncClient) -> None:
    hits = (await client.get("/api/v1/search", headers=svc(), params={"q": "testport"})).json()["data"]
    assert hits[0]["kind"] == "port" and hits[0]["score"] == 1.0


def test_track_segments_report_the_silence_they_hide() -> None:
    """A straight run simplified to one segment still reports the 20-minute hole inside it."""
    from analytics.trajectory import Fix
    from services.api.v1.vessels import _track_feature

    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    mins = [0, 1, 2, 3, 23, 24, 25]  # a 20-minute silence between minute 3 and 23
    fixes = [Fix(t=t0 + timedelta(minutes=m), lat=50.0, lon=1.0 + m * 0.002, sog=8.0, cog=90.0) for m in mins]
    f = _track_feature(1, fixes, t0, t0 + timedelta(hours=1), tolerance_m=25.0, max_points=500).model_dump()
    pts = f["properties"]["points"]
    assert len(pts) == 2  # collinear: only the ends survive
    assert pts[0]["gap_before_s"] is None and pts[1]["gap_before_s"] == 20 * 60
