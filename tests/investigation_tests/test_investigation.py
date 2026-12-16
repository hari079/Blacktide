"""Phase 8: signed agent messages, grounded claims, independent validation, API + export."""

from __future__ import annotations

import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
import pytest_asyncio
from investigation import security as sec
from investigation.claims import Claim, ungrounded_numbers

from analytics.geo import destination

DSN = os.environ.get("INGEST_TEST_DATABASE_URL")
ROOT = Path(__file__).resolve().parents[2]
SECRET = "agent-test-secret-" + "z" * 32
V = 232700001
SERVICE = "inv-test-token"


# -- security (no DB) -----------------------------------------------------------------------------
@pytest.fixture
def master(monkeypatch: pytest.MonkeyPatch) -> bytes:
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    return sec.master_secret()


def env(sender: str = "orchestrator", recipient: str = "validator", kind: str = "validate") -> sec.Envelope:
    return sec.Envelope(sender, recipient, kind, "inv-1", {"claims": [1, 2, 3]})


def test_signed_message_roundtrip_and_tampering(master: bytes) -> None:
    v = sec.Verifier(master)
    e = sec.sign(env(), sec.agent_key(master, "orchestrator"))
    v.verify(e, "validator")
    with pytest.raises(sec.SecurityError, match="replayed"):
        v.verify(e, "validator")
    t = sec.sign(env(), sec.agent_key(master, "orchestrator"))
    t.payload["claims"].append(4)  # tampered after signing
    with pytest.raises(sec.SecurityError, match="bad signature"):
        sec.Verifier(master).verify(t, "validator")
    forged = sec.sign(env(), sec.agent_key(master, "reporting"))  # signed with another agent's key
    with pytest.raises(sec.SecurityError, match="bad signature"):
        sec.Verifier(master).verify(forged, "validator")


def test_allow_list_freshness_and_recipient(master: bytes) -> None:
    bad_route = sec.sign(env("analytics", "validator", "validate"), sec.agent_key(master, "analytics"))
    with pytest.raises(sec.SecurityError, match="may not send"):
        sec.Verifier(master).verify(bad_route, "validator")
    stale = env()
    stale.ts = time.time() - 300
    sec.sign(stale, sec.agent_key(master, "orchestrator"))
    with pytest.raises(sec.SecurityError, match="stale"):
        sec.Verifier(master).verify(stale, "validator")
    with pytest.raises(sec.SecurityError, match="delivered to"):
        sec.Verifier(master).verify(sec.sign(env(), sec.agent_key(master, "orchestrator")), "reporting")


def test_circuit_breaker_and_quota() -> None:
    cb = sec.CircuitBreaker(threshold=2, cooldown_s=60)
    cb.failure()
    assert cb.allow()
    cb.failure()
    assert not cb.allow() and cb.state == "open"
    q = sec.Quota(2)
    q.take(2)
    with pytest.raises(sec.QuotaExceeded):
        q.take()


def test_master_secret_required(monkeypatch: pytest.MonkeyPatch) -> None:
    for k in ("AGENT_SIGNING_SECRET", "JWT_SECRET", "SHIP_JWT_SECRET"):
        monkeypatch.setenv(k, "short")
    with pytest.raises(sec.SecurityError):
        sec.master_secret()


def test_ungrounded_numbers() -> None:
    claims = [Claim("C1", "count", "12 position reports were received.", 12, {}, {}),
              Claim("C2", "metric", "Maximum reported speed: 14.5 kn.", 14.5, {}, {})]
    assert ungrounded_numbers("It sent 12 reports [C1] and peaked at 14.5 kn [C2].", claims) == set()
    assert ungrounded_numbers("It sent 13 reports and loitered for 3 hours [C1].", claims) == {"13", "3"}


# -- end-to-end on the test database ------------------------------------------------------------
pytestmark_db = pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")


def sql(q: str, *args: Any) -> list[tuple[Any, ...]]:
    assert DSN
    with psycopg.connect(DSN, autocommit=True) as conn:
        cur = conn.execute(q, args or None)
        return cur.fetchall() if cur.description else []


@pytest.fixture(scope="module")
def seeded() -> None:
    if not DSN:
        pytest.skip("INGEST_TEST_DATABASE_URL not set")
    subprocess.run([sys.executable, "-m", "alembic", "-x", f"url={DSN}", "upgrade", "head"],
                   cwd=ROOT, check=True, capture_output=True)
    sql("TRUNCATE vessel_positions, vessel_latest, vessels, vessel_static_history, anomalies, risk_scores, "
        "risk_history, investigations, port_calls, voyages, ports, places, api_users CASCADE")
    now = sql("SELECT date_trunc('second', now())")[0][0]
    sql("""INSERT INTO vessels (mmsi, name, imo, call_sign, vessel_class, flag_country, first_seen, last_seen)
           VALUES (%s, 'NORTHERN TEST', 9074729, 'MTST1', 'cargo', 'United Kingdom', %s, %s)""",
        V, now - timedelta(hours=3), now)
    rows = []
    for i in range(90):
        t = now - timedelta(minutes=90 - i)
        la, lo = destination(50.0, -2.0, 0, 12 * i / 60)
        rows.append((V, t, t, la, lo, lo, la, 12.0, 0.0, i == 45))
    with psycopg.connect(DSN, autocommit=True) as conn, conn.cursor() as cur:
        cur.executemany("""INSERT INTO vessel_positions (mmsi, event_time, received_at, lat, lon, geom, sog_knots,
                               cog_degrees, msg_type, suspect_jump, region, source)
                           VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s, %s,
                                   'PositionReport', %s, 'english_channel', 'aisstream')""", rows)
    # detected_at in the past: fleet counts exclude findings detected after the (second-rounded) window end,
    # and a fast run can start the investigation within the same second as this insert.
    sql("""INSERT INTO anomalies (mmsi, type, severity, score, window_start, window_end, detected_at, evidence, method)
           VALUES (%s, 'position_jump', 'high', 0.9, %s, %s, %s,
                   '{"summary": "Moved 16 nm in 0.5 min", "rule": "implied speed > 60 kn"}', 'rule.position_jump.v1')""",
        V, now - timedelta(minutes=46), now - timedelta(minutes=45), now - timedelta(minutes=44))
    sql("""INSERT INTO vessel_static_history (mmsi, observed_at, received_at, msg_type, name, destination)
           VALUES (%s, %s, %s, 'ShipStaticData', 'NORTHERN TEST', 'ROTTERDAM')""",
        V, now - timedelta(minutes=30), now - timedelta(minutes=30))


@pytest.mark.asyncio
async def test_investigation_validated_and_tamper_blocked(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from investigation.agents import run_investigation
    from investigation.validator import validate

    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    r = await run_investigation(DSN, str(uuid.uuid4()), "Did NORTHERN TEST spoof its position?", None, "24h")
    assert r["status"] == "validated", r.get("validation", {}).get("blocking") or r.get("error")
    rep = r["report"]
    assert rep["resolution"]["vessels"] == [V] and "name match" in rep["resolution"]["method"]
    kinds = {c["kind"] for c in rep["claims"]}
    assert {"identity", "count", "position", "metric", "anomaly", "absence"} <= kinds
    assert all(e["validation"] == "verified" for e in rep["evidence_table"])
    jump = next(c for c in rep["claims"] if c["kind"] == "anomaly")
    assert jump["evidence_ids"] and jump["explanation"].startswith("Rule/model: rule.position_jump.v1")
    assert jump["id"] in rep["answer"]["claim_ids"]  # 'spoof' focus pulls the jump into the answer
    assert any(c["text"].startswith("90 position reports") for c in rep["claims"])
    assert any(c["text"].startswith("1 of these reports were flagged") for c in rep["claims"])
    # plan_dag, three specialists, draft, explain, validate, render
    assert len([t for t in r["trace"] if t.get("kind") == "result"]) == 8 and not any("rejected" in t for t in r["trace"])
    assert rep["mode"] == "vessel" and rep["plan"]["source"] == "rules"
    assert {t["agent"] for t in rep["plan"]["tasks"]} == {"data_quality", "analytics", "route_intelligence"}
    assert all(c["evidence"]["sql_query_id"] == c["verify"]["type"] for c in rep["claims"])
    assert not rep["repairs"] and not rep["rejected_evidence"]
    route = next(x for x in rep["agent_runs"] if x["agent"] == "route_intelligence")
    # 'spoof' question, straight track, no stop at sea: route intelligence stops after inspecting the track
    assert [s["action"] for s in route["steps"]] == ["inspect_trajectory", "finish"]

    # The validator never trusts claim values: tamper with three claims and it blocks release.
    claims = [Claim.from_dict(c) for c in rep["claims"]]
    count = next(c for c in claims if c.verify.get("type") == "position_count" and not c.verify.get("suspect_jump"))
    count.verify["expected"] = 91
    ident = next(c for c in claims if c.verify.get("type") == "identity" and c.verify["field"] == "name")
    ident.verify["value"] = "SOMEONE ELSE"
    metric = next(c for c in claims if c.verify.get("metric") == "distance_nm")
    metric.verify["value"] = metric.verify["value"] + 5
    claims.append(Claim("C999", "metric", "An unverifiable statement.", 1, {"type": "vibes"}, {}))
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        res = await validate(conn, claims)
    assert res["status"] == "blocked"
    bad = {b["claim"]: b["status"] for b in res["blocking"]}
    assert bad == {count.id: "mismatch", ident.id: "mismatch", metric.id: "mismatch", "C999": "unsupported"}


@pytest.mark.asyncio
async def test_unknown_target_fails_cleanly(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from investigation.agents import run_investigation

    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    # A named ship that does not exist fails clearly...
    r = await run_investigation(DSN, str(uuid.uuid4()), "Did 999999999 go dark?", None, "24h")
    assert r["status"] == "failed" and "could not identify" in r["error"]
    r = await run_investigation(DSN, str(uuid.uuid4()), "Investigate", [999999999], "24h")
    assert r["status"] == "failed" and "could not identify" in r["error"]
    # ...while a question that names no ship is answered for the whole fleet instead of failing.
    r = await run_investigation(DSN, str(uuid.uuid4()), "What happened to the ghost ship?", None, "24h")
    assert r["status"] == "validated" and r["report"]["mode"] == "fleet"


@pytest.mark.asyncio
async def test_fleet_question_is_planned_answered_and_verified(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from investigation.agents import run_investigation
    from investigation.validator import validate

    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    r = await run_investigation(DSN, str(uuid.uuid4()), "Which cargo ships had impossible position jumps?", None, "24h")
    assert r["status"] == "validated", r.get("validation", {}).get("blocking") or r.get("error")
    rep = r["report"]
    assert rep["mode"] == "fleet" and rep["scope"]["classes"] == ["cargo"]
    assert rep["scope"]["anomaly_types"] == ["position_jump"] and r["mmsi"] == []
    by_type = {c["verify"]["type"]: c for c in rep["claims"]}
    assert by_type["fleet_vessel_count"]["value"] == 1  # the one seeded cargo ship
    assert by_type["fleet_anomaly_count"]["value"] == 1
    listed = by_type["anomaly"]
    assert listed["value"]["name"] == "NORTHERN TEST" and listed["verify"]["name"] == "NORTHERN TEST"
    assert listed["explanation"].startswith("Rule/model: rule.position_jump.v1")
    plain = rep["plain"]["fleet"]
    assert plain["headline"] == ("1 cargo ship in all monitored regions was active in the last 24 hours. "
                                 "1 impossible position jump was recorded, involving 1 ship.")
    assert all(e["validation"] == "verified" for e in rep["evidence_table"])
    names = [t.get("agent") for t in r["trace"] if t.get("agent")]
    assert names[:3] == ["planner", "planner", "fleet"] and not any("rejected" in t for t in r["trace"])

    # Region and time come from the question.
    r = await run_investigation(DSN, str(uuid.uuid4()), "How busy was the English Channel in the last hour?", None, "24h")
    assert r["status"] == "validated" and r["report"]["window"]["name"] == "1h"
    total = r["report"]["claims"][0]
    assert total["verify"]["regions"] == ["english_channel"] and total["value"] == 1

    # Tampered fleet counts and names are caught; the live-data tolerance never hides a real difference.
    claims = [Claim.from_dict(c) for c in rep["claims"]]
    vcount = next(c for c in claims if c.verify["type"] == "fleet_vessel_count")
    vcount.verify["expected"] = 4  # tolerance 2 covers 1..3 only
    acount = next(c for c in claims if c.verify["type"] == "fleet_anomaly_count" and not c.verify.get("distinct_vessels"))
    acount.verify["expected"] = 0
    named = next(c for c in claims if c.kind == "anomaly")
    named.verify["name"] = "SOMEONE ELSE"
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        res = await validate(conn, claims)
    assert {b["claim"] for b in res["blocking"]} == {vcount.id, acount.id, named.id}


@pytest.mark.asyncio
async def test_question_near_a_named_place_counts_a_circle(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from investigation.agents import run_investigation
    from investigation.validator import validate

    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    sql("DELETE FROM places")
    sql("""INSERT INTO places (id, name, ascii, country, country_name, admin1, population, lat, lon, geom) VALUES
           (1, 'Testhaven', 'Testhaven', 'GB', 'United Kingdom', 'England', 5000, 50.1, -2.0,
            ST_SetSRID(ST_MakePoint(-2.0, 50.1), 4326)::geography),
           (2, 'Testhaven', 'Testhaven', 'JP', 'Japan', 'Wakayama', 9000, 33.7, 136.0,
            ST_SetSRID(ST_MakePoint(136.0, 33.7), 4326)::geography)""")
    # Two places share the name: the larger one is used unless the question names the country.
    r = await run_investigation(DSN, str(uuid.uuid4()), "How busy is it near Testhaven?", None, "24h")
    assert r["status"] == "validated"
    total = r["report"]["claims"][0]
    assert total["verify"]["near"] == {"source": "place", "id": 2, "radius_m": 37040.0, "radius": "20 nm"} and total["value"] == 0
    assert any("2 places have this name" in x for x in r["report"]["scope"]["reading"])

    r = await run_investigation(DSN, str(uuid.uuid4()), "How busy is it near Testhaven, England?", None, "24h")
    assert r["status"] == "validated"
    total = r["report"]["claims"][0]
    assert total["verify"]["near"]["id"] == 1 and total["value"] == 1
    assert "within 20 nm of Testhaven, England, United Kingdom" in total["text"]

    # The validator takes the coordinates from the places table: pointing the claim at the other
    # Testhaven, or giving it an absurd radius, is caught.
    claims = [Claim.from_dict(c) for c in r["report"]["claims"]]
    moved = next(c for c in claims if c.verify["type"] == "fleet_vessel_count")
    moved.verify["near"] = {**moved.verify["near"], "id": 2}
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        res = await validate(conn, [moved])
    assert res["status"] == "blocked"


@pytest.mark.asyncio
async def test_llm_narrative_with_invented_numbers_is_rejected(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:
    from investigation import agents

    from ship_analytics import llm

    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("INVESTIGATION_LLM", "on")
    monkeypatch.setattr(llm.LLMProvider, "__init__", lambda self: None)
    monkeypatch.setattr(llm.LLMProvider, "chat", lambda self, s, u, temperature=0.2:
                        "The vessel went dark for 7 hours near 51.2 N [C1].")
    agents.llm_breaker.success()
    r = await agents.run_investigation(DSN, str(uuid.uuid4()), None, [V], "24h")
    assert r["status"] == "validated"
    assert "rejected" in r["report"]["answer"]["narrative_source"]
    assert "7 hours" not in r["report"]["answer"]["narrative"]


# -- API ----------------------------------------------------------------------------------------
@pytest_asyncio.fixture
async def api(seeded: None, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    from services.api.v1.app import create_app
    from services.api.v1.auth import hash_password
    from services.api.v1.config import get_api_settings
    from services.api.v1.db import close_pool, open_pool

    assert DSN
    for k, v in {"DATABASE_URL": DSN, "AUTH_MODE": "enabled", "JWT_SECRET": "i" * 40, "API_TOKEN": SERVICE,
                 "ENVIRONMENT": "test", "REALTIME_FEED": "false", "AGENT_SIGNING_SECRET": SECRET,
                 "AGENT_TRIGGERS": "false"}.items():
        monkeypatch.setenv(k, v)
    get_api_settings.cache_clear()
    sql("INSERT INTO api_users (username, password_hash, role) VALUES ('vee', %s, 'viewer') ON CONFLICT DO NOTHING",
        hash_password("viewer-password-9"))
    await open_pool()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://t",
                                 timeout=120) as c:
        yield c
    await close_pool()
    get_api_settings.cache_clear()


@pytest.mark.asyncio
async def test_api_create_get_export(api: httpx.AsyncClient) -> None:
    h = {"Authorization": f"Bearer {SERVICE}"}
    r = await api.post("/api/v1/investigations?wait=true", headers=h,
                       json={"mmsi": [V], "question": "any signs of going dark?", "window": "24h"})
    assert r.status_code == 202
    d = r.json()["data"]
    assert d["status"] == "validated" and d["report"]["validation_status"] == "validated" and d["trace"]
    inv = d["id"]
    got = (await api.get(f"/api/v1/investigations/{inv}", headers=h)).json()["data"]
    assert got["report"]["claims"] == d["report"]["claims"]
    pdf = await api.get(f"/api/v1/investigations/{inv}/export", headers=h, params={"format": "pdf"})
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF") and len(pdf.content) > 2000
    js = await api.get(f"/api/v1/investigations/{inv}/export", headers=h)
    assert js.json()["report"]["title"].startswith("Investigation: NORTHERN TEST")
    assert sql("SELECT count(*) FROM audit_log WHERE entity_id = %s AND action LIKE 'agent.%%'", inv)[0][0] >= 14
    m = (await api.get(f"/api/v1/investigations/{inv}/map", headers=h)).json()["data"]
    subject = m["vessels"][0]
    assert m["mode"] == "vessel" and subject["mmsi"] == V and subject["role"] == "subject"
    assert len(subject["track"]["coordinates"]) >= 2
    assert len(subject["track"]["times"]) == len(subject["track"]["coordinates"]) and subject["last"]

    blocked = str(uuid.uuid4())
    sql("""INSERT INTO investigations (id, created_by, window_name, status, report, validation)
           VALUES (%s, 'x', '24h', 'blocked', '{"secret": 1}', '{"status": "blocked", "counts": {"mismatch": 1},
                   "blocking": [{"claim": "C1"}]}')""", blocked)
    b = (await api.get(f"/api/v1/investigations/{blocked}", headers=h)).json()
    assert b["data"]["report"] is None and b["data"]["validation"]["blocking"] and "withheld" in b["meta"]["notes"][0]
    assert (await api.get(f"/api/v1/investigations/{blocked}/export", headers=h)).status_code == 409
    assert (await api.get(f"/api/v1/investigations/{blocked}/map", headers=h)).status_code == 409

    tok = (await api.post("/api/v1/auth/token", json={"username": "vee", "password": "viewer-password-9"})).json()
    vh = {"Authorization": f"Bearer {tok['access_token']}"}
    assert (await api.post("/api/v1/investigations", headers=vh, json={"mmsi": [V]})).status_code == 403
    assert (await api.post("/api/v1/investigations", headers=h, json={})).status_code == 422


@pytest.mark.asyncio
async def test_api_unanswered_and_agent_activity(api: httpx.AsyncClient) -> None:
    h = {"Authorization": f"Bearer {SERVICE}"}
    # A question about something AquaTrace has no data for is declined with guidance, not guessed at.
    r = await api.post("/api/v1/investigations?wait=true", headers=h,
                       json={"question": "What's the weather like in the English Channel?", "window": "24h"})
    d = r.json()["data"]
    assert d["status"] == "unanswered" and "no data about weather" in d["report"]["reason"]
    assert d["report"]["can_answer"] and d["report"]["suggestions"]
    vague = (await api.post("/api/v1/investigations?wait=true", headers=h,
                            json={"question": "Tell me something interesting", "window": "24h"})).json()["data"]
    assert vague["status"] == "unanswered" and "did not match anything" in vague["report"]["reason"]
    ok = (await api.post("/api/v1/investigations?wait=true", headers=h,
                         json={"question": "Which ships are the fastest right now?", "window": "24h"})).json()["data"]
    assert ok["status"] == "validated" and ok["report"]["scope"]["speed_now"]

    a = (await api.get("/api/v1/agents/activity", headers=h)).json()["data"]
    ids = [x["id"] for x in a["agents"]]
    assert ids[0] == "orchestrator" and {"planner", "fleet", "validator", "reporting"} <= set(ids)
    assert {(x["source"], x["target"]) for x in a["links"]} >= {("orchestrator", "planner"), ("orchestrator", "validator")}
    assert a["events"] and a["events"][0]["id"] > a["events"][-1]["id"]  # newest first
    fastest = next(r for r in a["runs"] if r["id"] == ok["id"])
    assert fastest["status"] == "validated" and fastest["mode"] == "fleet" and fastest["working"] == []
    assert [s["agent"] for s in fastest["steps"]][:3] == ["planner", "planner", "fleet"]
    assert all(s["done"] for s in fastest["steps"]) and fastest["plan_source"] == "rules"
    assert next(x for x in a["agents"] if x["id"] == "route_intelligence")["tool_specs"]
    prog = fastest["progress"]  # the live DAG, as the orchestrator left it
    assert prog["stage"] == "done" and prog["source"] == "rules" and prog["waves"] == [["T1"]]
    assert [(t["agent"], t["status"]) for t in prog["tasks"]] == [("fleet", "done")]
    assert prog["tasks"][0]["steps"] >= 1 and prog["tasks"][0]["step"]["state"] == "done"
    planner = next(x for x in a["agents"] if x["id"] == "planner")
    assert planner["stats"]["runs_24h"] >= 3 and planner["state"] == "idle"
    assert a["totals"]["by_status_24h"].get("unanswered", 0) >= 2
    assert {x["id"] for x in a["data_agents"]} >= {"producer", "writer", "ml"}
    tok = (await api.post("/api/v1/auth/token", json={"username": "vee", "password": "viewer-password-9"})).json()
    vh = {"Authorization": f"Bearer {tok['access_token']}"}
    assert (await api.get("/api/v1/agents/activity", headers=vh)).status_code == 200
    assert (await api.get("/api/v1/agents/activity")).status_code == 401


@pytest.mark.asyncio
async def test_place_is_read_from_the_analysts_words_when_a_rewrite_drops_it(seeded: None) -> None:
    from investigation import fleet

    assert DSN
    sql("DELETE FROM places")
    sql("""INSERT INTO places (id, name, ascii, country, country_name, admin1, population, lat, lon, geom) VALUES
           (1, 'Testhaven', 'Testhaven', 'GB', 'United Kingdom', 'England', 5000, 50.1, -2.0,
            ST_SetSRID(ST_MakePoint(-2.0, 50.1), 4326)::geography),
           (2, 'Testhaven', 'Testhaven', 'JP', 'Japan', 'Wakayama', 9000, 33.7, 136.0,
            ST_SetSRID(ST_MakePoint(136.0, 33.7), 4326)::geography)""")
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as conn:
        s = await fleet.plan(conn, "Traffic level near Testhaven", "24h", "how busy is it near testhaven, england?")
        assert s.near and s.near["id"] == 1
        s = await fleet.plan(conn, "Vessel traffic in the area", "24h", "how busy is it near testhaven, england?")
        assert s.near and s.near["id"] == 1
