"""Dynamic plans, typed evidence, specialist tool loops, validator feedback and event-driven triggers."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from investigation import agents, planning, react
from investigation import evidence as ev
from investigation import tools as tl
from investigation.security import Quota
from pydantic import ValidationError
from tests.investigation_tests.test_investigation import DSN, SECRET, V, seeded, sql  # noqa: F401


class FakeLLM:
    """Replies from a script, one entry per call; records what it was asked."""

    model = "fake"

    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.calls: list[str] = []

    def chat(self, system: str, user: str, temperature: float = 0.2, json_mode: bool = False) -> str:
        self.calls.append(user)
        r = self.replies.pop(0) if self.replies else {"thought": "done", "action": "finish", "args": {}}
        if isinstance(r, Exception):
            raise r
        return r if isinstance(r, str) else json.dumps(r)


# -- the planner's DAG (no DB) --------------------------------------------------------------------
def test_plan_schema_rejects_bad_dags() -> None:
    ok = planning.validate_plan({"tasks": [
        {"id": "T1", "agent": "route_intelligence", "vessel": "V1"},
        {"id": "T2", "agent": "analytics", "vessel": "V1"},
        {"id": "T3", "agent": "fleet", "question": "Are ships in the North Sea slowing down?", "depends_on": ["T1"]},
        {"id": "T4", "agent": "analytics", "vessel": "V1"}]}, ["V1"])  # duplicate of T2
    assert [t.id for t in ok.tasks] == ["T1", "T2", "T3"]
    assert [[t.id for t in w] for w in ok.waves()] == [["T1", "T2"], ["T3"]]
    bad = [
        ({"tasks": [{"id": "T1", "agent": "weather", "vessel": "V1"}]}, "agent"),
        ({"tasks": [{"id": "T1", "agent": "analytics"}]}, "needs a vessel"),
        ({"tasks": [{"id": "T1", "agent": "fleet"}]}, "needs a question"),
        ({"tasks": [{"id": "T1", "agent": "analytics", "vessel": "V2"}]}, "refer to vessels"),
        ({"tasks": [{"id": "T1", "agent": "analytics", "vessel": "V1", "depends_on": ["T2"]},
                    {"id": "T2", "agent": "data_quality", "vessel": "V1", "depends_on": ["T1"]}]}, "cycle"),
        ({"tasks": [{"id": "T1", "agent": "analytics", "vessel": "V1", "depends_on": ["T9"]}]}, "unknown task"),
        ({"tasks": [{"id": "T1", "agent": "analytics", "vessel": "V1", "sql": "DROP TABLE x"}]}, "extra"),
        ({"tasks": []}, "at least 1"),
    ]
    for raw, why in bad:
        with pytest.raises((ValidationError, ValueError), match=why):
            planning.validate_plan(raw, ["V1"])


def test_guardrails_and_rule_plan() -> None:
    plan = planning.validate_plan({"tasks": [{"id": "T1", "agent": "route_intelligence", "vessel": "V1"}]},
                                  ["V1", "V2"])
    plan, notes = planning.guardrails(plan, ["V1", "V2"])
    got = {(t.agent, t.vessel) for t in plan.tasks}
    assert ("data_quality", "V1") in got and {("data_quality", "V2"), ("analytics", "V2")} <= got and len(notes) == 2
    q = "Did LINDANGER divert because of weather, or is the whole fleet in the North Sea slowing down?"
    rp = planning.rule_plan(q, [{"mmsi": 1, "name": "LINDANGER"}], False)
    assert {t.agent for t in rp.tasks} == {"data_quality", "analytics", "route_intelligence", "fleet"}
    assert rp.unsupported == ["weather or sea conditions"]
    assert {t.agent for t in planning.rule_plan("Did LINDANGER spoof?", [{"mmsi": 1, "name": "L"}], False).tasks} \
        == {"data_quality", "analytics", "route_intelligence"}


@pytest.mark.asyncio
async def test_llm_plan_is_validated_retried_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_PLANNER", "llm")
    react.reasoner_breaker.success()
    vessels = [{"mmsi": 257000000, "name": "LINDANGER"}]
    q = "Did LINDANGER divert because of weather, or is the whole fleet in the North Sea slowing down?"
    good = {"tasks": [{"id": "T1", "agent": "route_intelligence", "vessel": "V1", "purpose": "diversion"},
                      {"id": "T2", "agent": "analytics", "vessel": "V1", "purpose": "slowing"},
                      {"id": "T3", "agent": "fleet", "question": "Are ships in the North Sea slowing down?"}],
            "unsupported": ["weather"]}
    llm = FakeLLM([{"tasks": [{"id": "T1", "agent": "route_intelligence", "vessel": "V7"}]}, good])
    r = await planning.make_plan(q, vessels, "24h", False, llm)
    assert r["source"] == "llm" and [a["ok"] for a in r["attempts"]] == [False, True]
    assert "refer to vessels" in r["attempts"][0]["problem"] and "rejected" in llm.calls[1]
    agents_by = {(t.agent, t.vessel) for t in r["plan"].tasks}
    assert ("data_quality", "V1") in agents_by  # guardrail
    assert r["plan"].unsupported == ["weather"] and any(t.agent == "fleet" for t in r["plan"].tasks)
    # Two invalid plans: the rule planner takes over and says why.
    bad = {"tasks": [{"id": "T1", "agent": "fleet"}]}
    r = await planning.make_plan(q, vessels, "24h", False, FakeLLM([bad, bad]))
    assert r["source"] == "rules" and "failed validation twice" in r["notes"][0]
    # Model unreachable: rules, and the breaker counts it.
    r = await planning.make_plan(q, vessels, "24h", False, FakeLLM([ConnectionError("down")]))
    assert r["source"] == "rules" and "ConnectionError" in r["notes"][0]
    react.reasoner_breaker.success()


# -- typed evidence (no DB) -----------------------------------------------------------------------
def _item(**over: Any) -> dict[str, Any]:
    base = {"metric_name": "trajectory.max_speed_knots", "value": 26.807, "sql_query_id": "recompute",
            "params": {"metric": "max_speed_knots", "mmsi": V, "start": "2026-12-04T00:00:00+00:00",
                       "end": "2026-12-04T12:00:00+00:00", "value": 26.807},
            "time_window": {"start": "2026-12-04T00:00:00+00:00", "end": "2026-12-04T12:00:00+00:00"},
            "confidence": 0.95, "kind": "metric", "section": "movement", "statement": "Maximum reported speed: 26.8 kn.",
            "agent": "analytics", "tool": "trajectory_summary"}
    return {**base, **over}


def test_evidence_items_are_strict() -> None:
    ok, bad = ev.accept([
        _item(),
        _item(note="free text from a model"),                      # unknown field
        _item(sql_query_id="SELECT * FROM vessels"),               # not a registered query
        _item(statement="Maximum reported speed: 31 kn, likely evading."),  # number not in the item
        _item(confidence=1.4),
        "a sentence instead of an item",
    ])
    assert len(ok) == 1 and ok[0].to_verify()["type"] == "recompute" and len(bad) == 5
    reasons = " ".join(b["reason"] for b in bad)
    assert "Extra inputs" in reasons and "unregistered" in reasons and "not in the item" in reasons
    d = tl.draft("position", "First position in the window: 2026-12-04T01:02:03Z at 50.12346, -2.00000.",
                 {"t": "2026-12-04T01:02:03+00:00", "lat": 50.12346, "lon": -2.0},
                 {"type": "fix_at", "mmsi": V, "t": "2026-12-04T01:02:03+00:00", "lat": 50.123456, "lon": -2.0},
                 {"agent": "data_quality", "tool": "count_positions"}, "data_quality", metric="position.first")
    item = ev.from_draft(d)
    assert item.metric_name == "position.first" and item.key == ("position.first", V) and item.confidence == 1.0
    assert ev.metric_name_for({"type": "fleet_risk_count", "level": "HIGH", "regions": ["north_sea"],
                               "expected": 3}) != ev.metric_name_for({"type": "fleet_risk_count", "level": "CRITICAL",
                                                                      "regions": ["north_sea"], "expected": 3})


# -- validator feedback: triage and revision (no DB) ----------------------------------------------
def _claim(cid: str, kind: str = "metric", value: int = 5) -> dict[str, Any]:
    item = ev.EvidenceItem.model_validate(_item(metric_name=f"m.{cid.lower()}", value=value,
                                                statement=f"{value} things.", kind=kind,
                                                params={"metric": "stops", "mmsi": V, "value": value}))
    from investigation.claims import Claim

    return Claim.from_evidence(cid, item).to_dict()


def test_triage_drops_or_requeries_and_revise_replaces_by_key() -> None:
    claims = [_claim("C1"), _claim("C2"), _claim("C3", kind="anomaly")]
    fails = [{"claim": "C1", "status": "mismatch", "check": "recompute", "expected": 5, "found": 6},
             {"claim": "C2", "status": "unsupported"}, {"claim": "C3", "status": "mismatch"}]
    first = {d["claim"]: d for d in agents._triage({"failures": fails, "claims": claims, "answer_claim_ids": [],
                                                    "attempt": 1})["decisions"]}
    assert first["C1"]["action"] == "requery" and first["C1"]["tool"] == "trajectory_summary"
    assert first["C1"]["discrepancy"]["found"] == 6 and first["C2"]["action"] == "drop"
    last = {d["claim"]: d for d in agents._triage({"failures": fails, "claims": claims, "answer_claim_ids": [],
                                                   "attempt": 2})["decisions"]}
    assert last["C1"]["action"] == "drop" and last["C3"]["action"] == "requery"  # anomalies are essential
    fresh = _item(metric_name="m.c1", value=6, statement="6 things.", params={"metric": "stops", "mmsi": V, "value": 6})
    other = _item(metric_name="m.unrelated", value=1, statement="1 thing.",
                  params={"metric": "stops", "mmsi": V, "value": 1})
    out = agents._revise({"claims": claims, "drop": ["C2"], "replacements": {"C1": [other, fresh], "C3": [other]}})
    by = {c["id"]: c for c in out["claims"]}
    assert set(by) == {"C1", "C3"} and by["C1"]["value"] == 6 and by["C1"]["text"] == "6 things."
    assert out["changed"] == ["C1"] and out["unresolved"] == ["C3"]


# -- specialist loops (no DB: fake tools) ---------------------------------------------------------
def _fake_tools(monkeypatch: pytest.MonkeyPatch, sea_stop: bool) -> list[str]:
    ran: list[str] = []

    def tool(name: str, obs: dict[str, Any], claims: int = 1) -> react.Tool:
        async def run(ctx: react.Ctx, a: Any) -> dict[str, Any]:
            ran.append(name)
            drafts = [tl.draft("count", f"{i} {name} result.", i, {"type": "anomaly_count", "mmsi": V,
                                                                    "anomaly_type": name, "start": "a", "end": "b",
                                                                    "expected": i},
                               {"agent": "route_intelligence", "tool": name}, "route") for i in range(claims)]
            return tl.result(drafts, {}, obs)
        orig = next(t for t in react.TOOLS["route_intelligence"] if t.name == name)
        return react.Tool(name, "route_intelligence", orig.doc, orig.args, run, orig.cost, orig.core)

    stop = {"start": "2026-12-04T01:00:00Z", "end": "2026-12-04T02:00:00Z", "duration_min": 60.0, "lat": 55.1,
            "lon": 3.2, "in_port": False}
    monkeypatch.setitem(react.TOOLS, "route_intelligence", [
        tool("inspect_trajectory", {"straightness_index": 0.98, "stops_at_sea": [stop] if sea_stop else [],
                                    "stops_in_port": []}, 0),
        tool("query_port_calls", {"port_calls": []}), tool("declared_destinations", {}),
        tool("lane_deviation", {}), tool("find_nearby_vessels", {"nearby_vessels": 1}),
        tool("list_close_encounters", {"encounters": []})])
    return ran


def _ctx(question: str) -> react.Ctx:
    end = datetime(2026, 12, 4, 12, tzinfo=UTC)
    return react.Ctx(conn=None, question=question, focus=agents.focus_of(question), start=end - timedelta(hours=24),
                     end=end, window="24h", vessel={"mmsi": V, "name": "NORTHERN TEST"})


@pytest.mark.asyncio
async def test_route_loop_stops_early_or_checks_a_sea_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    ran = _fake_tools(monkeypatch, sea_stop=False)
    out = await react.run_specialist("route_intelligence", _ctx("Did it spoof its position?"), Quota(30), mode="rules")
    assert ran == ["inspect_trajectory"] and out["stop_reason"] == "finished"
    assert "straightness 0.98" in out["steps"][-1]["thought"]
    ran = _fake_tools(monkeypatch, sea_stop=True)
    out = await react.run_specialist("route_intelligence", _ctx("Did it meet another ship?"), Quota(30), mode="rules")
    assert ran[:2] == ["inspect_trajectory", "find_nearby_vessels"] and "list_close_encounters" in ran
    near = next(s for s in out["steps"] if s["action"] == "find_nearby_vessels")
    assert near["args"]["lat"] == 55.1 and "transfer" in near["thought"]


@pytest.mark.asyncio
async def test_llm_reasoner_validated_guarded_and_budgeted(monkeypatch: pytest.MonkeyPatch) -> None:
    react.reasoner_breaker.success()
    ran = _fake_tools(monkeypatch, sea_stop=True)
    llm = FakeLLM([
        {"thought": "Ports matter.", "action": "query_port_calls", "args": {}},
        {"thought": "Ports again.", "action": "query_port_calls", "args": {}},                     # a repeat
        {"thought": "Enough.", "action": "finish", "args": {}},                                     # too early
    ])
    out = await react.run_specialist("route_intelligence", _ctx("Did it meet another ship at sea?"), Quota(30),
                                     llm=llm, mode="llm")
    by = [(s["by"], s["action"], s.get("rejected")) for s in out["steps"]]
    assert by == [
        ("rules", "inspect_trajectory", None),  # the core inspection is not up for debate
        ("llm", "query_port_calls", None),
        ("llm", "query_port_calls", "query_port_calls was already called with these arguments"),
        ("rules (model step rejected)", "find_nearby_vessels", None),
        ("llm", "finish", "finished before a check this question requires"),
        ("guardrail", "list_close_encounters", None),
        ("rules (model step rejected)", "finish", None)]  # two invalid model steps: the rules finish the loop
    assert out["stop_reason"] == "finished" and "2 invalid steps" in out["reasoner_note"]
    ran = _fake_tools(monkeypatch, sea_stop=False)
    out = await react.run_specialist("route_intelligence", _ctx("Where was it going?"), Quota(30), mode="llm",
                                     llm=FakeLLM([{"thought": "Query directly.", "action": "run_sql",
                                                   "args": {"q": "DROP TABLE vessels"}}]))
    assert out["steps"][1]["rejected"] == "unknown tool 'run_sql'" and "run_sql" not in ran
    # Quota: the loop stops and passes on what it gathered.
    ran = _fake_tools(monkeypatch, sea_stop=True)
    out = await react.run_specialist("route_intelligence", _ctx("Did it meet another ship?"), Quota(3), mode="rules")
    assert out["stop_reason"].startswith("tool-call quota reached") and ran == ["inspect_trajectory"]
    assert out["steps"][-1]["rejected"].startswith("tool-call quota")
    # Model down mid-loop: the rule policy finishes the job.
    ran = _fake_tools(monkeypatch, sea_stop=False)
    out = await react.run_specialist("route_intelligence", _ctx("Where was it going?"), Quota(30),
                                     llm=FakeLLM([TimeoutError()]), mode="llm")
    assert "unavailable" in out["reasoner_note"] and "declared_destinations" in ran
    react.reasoner_breaker.success()


# -- end to end on the test database --------------------------------------------------------------
def test_question_topics_and_fleet_wording() -> None:
    q = "Where was MARIBO MAERSK going, and did it stop at sea near other ships?"
    assert set(agents.focus_of(q)) == {"route", "rendezvous"} and not planning.wants_fleet(q)
    assert agents.focus_of("Where is ODIN headed?") == ["route"] and agents.focus_of("Who owns ODIN?") == []
    assert planning.wants_fleet("Did HALDIS divert, or is the whole North Sea fleet slowing?")
    assert planning.wants_fleet("Is ODIN faster than other ships?")
    assert planning.rule_plan(q, [{"mmsi": 1, "name": "M"}], False).tasks[-1].agent == "route_intelligence"


@pytest.mark.asyncio
async def test_named_ship_with_only_unsupported_topics_is_declined(seeded: None,  # noqa: F811
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    r = await agents.run_investigation(DSN, str(uuid.uuid4()), "Who owns NORTHERN TEST?", None, "24h")
    assert r["status"] == "unanswered" and r["mmsi"] == [V]
    assert "owners" in r["error"] and "NORTHERN TEST" in r["error"] and r["report"]["suggestions"]
    r = await agents.run_investigation(DSN, str(uuid.uuid4()), "Did NORTHERN TEST slow down because of weather?",
                                       None, "24h")
    assert r["status"] == "validated" and r["report"]["plan"]["unsupported"] == ["weather or sea conditions"]


@pytest.mark.asyncio
async def test_mixed_plan_from_the_model(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("AGENT_PLANNER", "llm")
    react.reasoner_breaker.success()
    plan = {"tasks": [{"id": "T1", "agent": "analytics", "vessel": "V1", "purpose": "did it slow down"},
                      {"id": "T2", "agent": "fleet", "question": "How many cargo ships were in the English Channel?",
                       "purpose": "is the fleet slowing"}], "unsupported": ["weather"]}
    monkeypatch.setattr("ship_analytics.llm.LLMProvider.__init__", lambda self: None)
    monkeypatch.setattr("ship_analytics.llm.LLMProvider.chat",
                        lambda self, s, u, temperature=0.2, json_mode=False: json.dumps(plan))
    q = "Did NORTHERN TEST slow down because of weather, or are all cargo ships in the English Channel slowing?"
    r = await agents.run_investigation(DSN, str(uuid.uuid4()), q, None, "24h")
    assert r["status"] == "validated", r.get("validation", {}).get("blocking") or r.get("error")
    rep = r["report"]
    assert rep["mode"] == "mixed" and rep["plan"]["source"] == "llm" and rep["plan"]["unsupported"] == ["weather"]
    assert {t["agent"] for t in rep["plan"]["tasks"]} == {"analytics", "fleet", "data_quality"}  # + guardrail
    assert rep["plan"]["waves"] == [["T1", "T2", "T3"]]
    assert rep["plain"]["vessels"][0]["mmsi"] == V and rep["plain"]["fleet"]["headline"].startswith("1 cargo ship")
    assert {c["source"]["agent"] for c in rep["claims"]} == {"analytics", "fleet", "data_quality"}


@pytest.mark.asyncio
async def test_many_repeated_fleet_tasks_are_read_once_and_merged(seeded: None,  # noqa: F811
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    """A model plan with many fleet sub-questions that read the same (or read nothing, like "24h") must
    not use up the planner's quota: each distinct question is read once and same-scope tasks merge."""
    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("AGENT_PLANNER", "llm")
    react.reasoner_breaker.success()
    sql("DELETE FROM places")
    sql("""INSERT INTO places (id, name, ascii, country, country_name, admin1, population, lat, lon, geom) VALUES
           (7, 'Testhaven', 'Testhaven', 'GB', 'United Kingdom', 'England', 5000, 50.1, -2.0,
            ST_SetSRID(ST_MakePoint(-2.0, 50.1), 4326)::geography)""")
    sql("INSERT INTO place_names (place_id, name) VALUES (7, 'san miguel de testhaven')")
    tasks = [{"id": f"T{i + 1}", "agent": "fleet", "question": q, "purpose": "count"}
             for i, q in enumerate(["near san miguel de testhaven", "24h"] * 5)]
    monkeypatch.setattr("ship_analytics.llm.LLMProvider.__init__", lambda self: None)
    monkeypatch.setattr("ship_analytics.llm.LLMProvider.chat",
                        lambda self, s, u, temperature=0.2, json_mode=False: json.dumps({"tasks": tasks}))
    r = await agents.run_investigation(DSN, str(uuid.uuid4()), "how many vessels are tracked near san miguel de "
                                       "testhaven", None, "24h")
    assert r["status"] == "validated", r.get("error") or r.get("validation", {}).get("blocking")
    rep = r["report"]
    assert [t["agent"] for t in rep["plan"]["tasks"]] == ["fleet"]
    total = rep["claims"][0]
    assert total["verify"]["near"]["id"] == 7 and total["value"] == 1


@pytest.mark.asyncio
async def test_validator_feedback_corrects_or_blocks(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    assert DSN
    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    real = tl.dq_positions
    calls = {"n": 0}

    async def stale_once(conn: Any, v: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
        out = await real(conn, v, start, end)
        calls["n"] += 1
        if calls["n"] == 1:  # first answer is off by one, as if counted before late reports arrived
            c = out["claims"][0]
            c["value"] += 1
            c["verify"]["expected"] += 1
            c["text"] = c["text"].replace(f"{c['value'] - 1} position", f"{c['value']} position")
        return out

    monkeypatch.setattr(tl, "dq_positions", stale_once)
    r = await agents.run_investigation(DSN, str(uuid.uuid4()), "Did NORTHERN TEST go dark?", None, "24h")
    assert r["status"] == "validated", r.get("validation")
    rep = r["report"]
    (round1,) = rep["repairs"]
    (d,) = round1["decisions"]
    assert d["action"] == "requery" and d["tool"] == "count_positions" and d["discrepancy"]["found"] == 90
    assert round1["after"] == {d["claim"]: "verified"} and calls["n"] == 2
    assert next(c for c in rep["claims"] if c["id"] == d["claim"])["value"] == 90
    assert r["validation"]["rounds"] == 1
    kinds = [t.get("kind") for t in r["trace"]]
    assert {"validation_failed", "requery", "revise"} <= set(kinds)

    # Always wrong: re-queried twice, then dropped (the answer does not rest on the count)...
    async def always(conn: Any, v: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
        calls["n"] = 0
        return await stale_once(conn, v, start, end)

    monkeypatch.setattr(tl, "dq_positions", always)
    r = await agents.run_investigation(DSN, str(uuid.uuid4()), "Did NORTHERN TEST go dark?", None, "24h")
    assert r["status"] == "validated" and [x["decisions"][0]["action"] for x in r["report"]["repairs"]] == \
        ["requery", "drop"]
    assert not any(c["text"].startswith("91 position") for c in r["report"]["claims"])

    # ...but an essential claim that stays wrong blocks the report after two rounds.
    real_an = tl.an_anomalies

    async def bad_anomaly(conn: Any, v: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
        out = await real_an(conn, v, start, end)
        for c in out["claims"]:
            if c["kind"] == "anomaly":
                c["verify"]["severity"] = "critical"
        return out

    monkeypatch.setattr(tl, "dq_positions", real)
    monkeypatch.setattr(tl, "an_anomalies", bad_anomaly)
    r = await agents.run_investigation(DSN, str(uuid.uuid4()), "Did NORTHERN TEST spoof its position?", None, "24h")
    assert r["status"] == "blocked" and r["validation"]["rounds"] == 2
    assert r["validation"]["blocking"][0]["check"] == "anomaly"


@pytest.mark.asyncio
async def test_nearby_vessels_tool_is_verified_independently(seeded: None) -> None:  # noqa: F811
    assert DSN
    from investigation.claims import Claim
    from investigation.validator import validate

    now = datetime.now(UTC)
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True,
                                                     row_factory=psycopg.rows.dict_row) as c:
        out = await tl.ro_nearby(c, {"mmsi": 999000001}, 50.0, -2.0, now - timedelta(hours=3), now, 30.0)
        item = ev.from_draft(out["claims"][0])
        assert item.value == {"count": 1, "others": [V]} and item.params["radius_nm"] == 5.0  # clamped
        good = Claim.from_evidence("C1", item)
        bad = Claim.from_evidence("C2", item)
        bad.verify["others"] = [V, 123456789]
        res = await validate(c, [good, bad])
    assert [x["status"] for x in res["results"]] == ["verified", "mismatch"]


@pytest.mark.asyncio
async def test_data_agent_trigger_starts_a_verified_brief(seeded: None, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    assert DSN
    from investigation import triggers
    from investigation.security import sign

    monkeypatch.setenv("AGENT_SIGNING_SECRET", SECRET)
    monkeypatch.setattr("investigation.answer.answer", _fake_answer)
    sql("DELETE FROM agent_triggers")
    sql("DELETE FROM investigations WHERE origin = 'trigger'")
    aid = sql("SELECT id FROM anomalies WHERE mmsi = %s AND type = 'position_jump'", V)[0][0]
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as c:
        assert not await triggers.publish(c, aid, V, "position_jump", "low", "minor")  # below the bar
        assert await triggers.publish(c, aid, V, "position_jump", "high", "Moved 16 nm in 0.5 min")
        assert not await triggers.publish(c, aid, V, "position_jump", "high", "again")  # one per finding
        # A forged trigger: signed with the wrong agent's key.
        forged = triggers.make_envelope("data.dark", {"anomaly_id": None, "mmsi": V, "anomaly_type": "ais_gap",
                                                      "severity": "critical"})
        forged = sign(forged, b"x" * 32)
        from dataclasses import asdict

        await c.execute("INSERT INTO agent_triggers (sender, kind, mmsi, anomaly_type, severity, envelope) "
                        "VALUES ('data.dark', 'trigger', %s, 'ais_gap', 'critical', %s)", (V, json.dumps(asdict(forged))))
    service = triggers.TriggerService(DSN)
    out = await service.process_pending(5)
    assert out[0]["status"] == "validated" and out[1]["status"] == "rejected" and "bad signature" in out[1]["reason"]
    inv = sql("SELECT origin, created_by, status, report FROM investigations WHERE id = %s", out[0]["investigation"])[0]
    assert inv[0] == "trigger" and inv[1] == "agent:data.vessels" and inv[2] == "validated"
    report = inv[3]
    assert report["origin"] == "trigger" and report["trigger"]["anomaly_id"] == aid
    assert report["plan"]["source"] == "trigger policy" and report["ai_answer"]["status"] == "grounded"
    assert report["title"].startswith("Automatic brief: NORTHERN TEST")
    rows = sql("SELECT status, investigation_id IS NOT NULL FROM agent_triggers ORDER BY id")
    assert rows == [("done", True), ("rejected", False)]
    # The policy: one automatic brief per ship per period.
    async with await psycopg.AsyncConnection.connect(DSN, autocommit=True, row_factory=psycopg.rows.dict_row) as c:
        aid2 = sql("""INSERT INTO anomalies (mmsi, type, severity, score, window_start, window_end, evidence, method)
                      VALUES (%s, 'ais_gap', 'critical', 0.9, now() - interval '3 hours', now(), '{"summary": "silent"}', 'rule.x')
                      RETURNING id""", V)[0][0]
        assert await triggers.publish(c, aid2, V, "ais_gap", "critical", "silent")
    (skipped,) = await service.process_pending(5)
    assert skipped["status"] == "skipped" and "already briefed" in skipped["reason"]
    sql("DELETE FROM anomalies WHERE id = %s", aid2)


async def _fake_answer(question: str | None, report: dict[str, Any], llm: Any = None) -> dict[str, Any]:
    return {"status": "grounded", "text": "Checked [C1].", "cited": ["C1"], "reason": "test", "model": "fake",
            "question": question, "ms": 1, "attempts": [], "fallback": None}
