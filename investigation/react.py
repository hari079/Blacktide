"""Specialist agents as budgeted Reason + Act loops.

Each specialist (Data quality, Analytics, Route intelligence, Fleet) owns a small set of typed,
read-only tools. A loop runs ``Thought -> Tool call -> Observation`` until the reasoner finishes,
the step limit is reached, or the agent's tool-call quota (``security.AGENT_QUOTAS``) runs out; in
every case the evidence gathered so far is returned.

Two reasoners decide the next step:

* ``llm``: the local model reads the question, the tool docstrings and the observations so far and
  replies ``{"thought", "action", "args"}``. Its choice is validated (known tool, typed arguments,
  not a repeat) before anything runs.
* ``rules``: a fixed policy over the same observations. It is used when the model is switched off
  (``AGENT_REASONER=rules``), unreachable, or proposes an invalid step, and it supplies guardrails:
  checks a question cannot be answered without (e.g. other ships near a stop at sea when the
  question is about meetings) run even if the model finishes early.

Thoughts are kept in the step log for the analyst; they never reach the Investigation agent. Only
tool results do, as typed ``EvidenceItem``s.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from investigation import fleet, tools
from investigation.evidence import EvidenceItem, from_draft
from investigation.security import CircuitBreaker, Quota, QuotaExceeded

MAX_STEPS = 7  # tool calls per specialist per task, on top of the quota
MAX_MODEL_REJECTIONS = 2  # after this many invalid model steps, the rule policy finishes the loop
MAX_MODEL_DECISIONS = 4   # model decisions per loop; the rule policy completes anything left (latency bound)
LLM_DECISION_TIMEOUT_S = 25.0
reasoner_breaker = CircuitBreaker(threshold=2, cooldown_s=300)


@dataclass
class Ctx:
    conn: Any
    question: str | None
    focus: list[str]
    start: datetime
    end: datetime
    window: str
    vessel: dict[str, Any] | None = None
    scope: dict[str, Any] | None = None
    places: Any = None
    cache: dict[Any, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)  # what upstream tasks found, for the reasoner
    on_step: Callable[[dict[str, Any]], None] | None = None  # live progress (the Agents tab's DAG)


def _emit(ctx: Ctx, step: dict[str, Any]) -> None:
    if ctx.on_step:
        try:
            ctx.on_step(step)
        except Exception:  # progress is cosmetic; it never stops the loop
            pass


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="ignore")  # a model may add arguments these tools do not take


class NearbyArgs(BaseModel):
    model_config = ConfigDict(extra="ignore")
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    start: str = Field(description="ISO time, inside the investigation window")
    end: str = Field(description="ISO time, inside the investigation window")
    radius_nm: float = Field(default=1.0, ge=0.1, le=5.0)


Runner = Callable[[Ctx, BaseModel], Awaitable[dict[str, Any]]]


@dataclass
class Tool:
    name: str
    agent: str
    doc: str
    args: type[BaseModel]
    run: Runner
    cost: int = 1
    core: bool = False  # always the first step: the inspection every decision builds on

    def signature(self) -> str:
        props = self.args.model_json_schema().get("properties", {})
        a = ", ".join(f"{k}: {v.get('type', 'any')}" for k, v in props.items())
        return f"{self.name}({a})"


def _in_window(ctx: Ctx, iso: str, default: datetime) -> datetime:
    try:
        t = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return default
    if t.tzinfo is None:
        t = t.replace(tzinfo=ctx.start.tzinfo)
    return min(max(t, ctx.start), ctx.end)


async def _nearby(ctx: Ctx, a: BaseModel) -> dict[str, Any]:
    assert isinstance(a, NearbyArgs) and ctx.vessel
    s, e = _in_window(ctx, a.start, ctx.start), _in_window(ctx, a.end, ctx.end)
    if e <= s:
        s, e = ctx.start, ctx.end
    return await tools.ro_nearby(ctx.conn, ctx.vessel, a.lat, a.lon, s, e, a.radius_nm)


async def _places(ctx: Ctx) -> Any:
    if ctx.places is None:
        from analytics.places import PlaceIndex

        ctx.places = await PlaceIndex.load(ctx.conn)
    return ctx.places


async def _traj_start(ctx: Ctx) -> datetime:
    payload = await tools.trajectory(ctx.conn, ctx.vessel or {}, ctx.window, ctx.end, await _places(ctx), ctx.cache)
    return payload["window_start"]  # type: ignore[no-any-return]


def _v(ctx: Ctx) -> dict[str, Any]:
    assert ctx.vessel is not None
    return ctx.vessel


async def _an_traj(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.an_trajectory(c.conn, _v(c), c.window, c.end, await _places(c), c.cache)


async def _an_gaps(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.an_gaps(c.conn, _v(c), c.window, c.end, await _places(c), c.cache)


async def _an_anoms(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.an_anomalies(c.conn, _v(c), await _traj_start(c), c.end)


async def _ro_inspect(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.ro_inspect(c.conn, _v(c), c.window, c.end, await _places(c), c.cache)


async def _dq_positions(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.dq_positions(c.conn, _v(c), c.start, c.end)


async def _dq_identity(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return tools.dq_identity(_v(c))


async def _dq_outages(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.dq_outages(c.conn, c.start, c.end)


async def _an_risk(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.an_risk(c.conn, _v(c))


async def _ro_calls(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.ro_port_calls(c.conn, _v(c), c.start, c.end)


async def _ro_dest(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.ro_destinations(c.conn, _v(c), c.start, c.end)


async def _ro_lane(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.ro_lane(c.conn, _v(c), c.end)


async def _ro_enc(c: Ctx, _: BaseModel) -> dict[str, Any]:
    return await tools.ro_encounters(c.conn, _v(c), c.start, c.end)


def _fleet_tool(name: str) -> Runner:
    async def run(c: Ctx, _: BaseModel) -> dict[str, Any]:
        s = c.scope or {}
        if name == "traffic":
            claims = await fleet.traffic(c.conn, s, c.start, c.end, breakdown="traffic" in s.get("intents", []))
            n = claims[0]["value"] if claims else 0
            return tools.result(claims, {}, {"active_vessels": n, "breakdown": [x["value"] for x in claims[1:6]]})
        if name == "anomalies":
            claims, facts = await fleet.anomalies(c.conn, s, c.start, c.end)
            by: dict[str, int] = {}
            for x in claims:
                if x["kind"] == "anomaly":
                    by[x["value"]["type"]] = by.get(x["value"]["type"], 0) + 1
            return tools.result(claims, {"analytics": {"anomalies": facts}}, {"warnings": by})
        if name == "risk":
            claims = await fleet.risk(c.conn, s, c.end)
            return tools.result(claims, {}, {"risk_claims": len(claims)})
        if name == "ports":
            claims = await fleet.ports(c.conn, s, c.start, c.end)
            return tools.result(claims, {}, {"port_claims": len(claims)})
        claims = await fleet.speed(c.conn, s, c.start, c.end)
        return tools.result(claims, {}, {"speed_claims": len(claims)})
    return run


TOOLS: dict[str, list[Tool]] = {
    "data_quality": [
        Tool("count_positions", "data_quality", "Count the vessel's position reports, first and last fix, median "
             "reporting interval and longest silence. Always first.", NoArgs, _dq_positions, core=True),
        Tool("get_identity", "data_quality", "Name, IMO, call sign, type and flag the vessel broadcasts. Use for "
             "any question about who the vessel is, and to anchor the report.", NoArgs, _dq_identity),
        Tool("check_feed_outages", "data_quality", "Periods when AquaTrace itself received nothing. Use when the "
             "vessel had long silences or the question is about going dark, so silence is not wrongly blamed on "
             "the ship.", NoArgs, _dq_outages),
    ],
    "analytics": [
        Tool("trajectory_summary", "analytics", "Distance, top and average speed, stops and straightness of the "
             "cleaned track. Always first.", NoArgs, _an_traj, cost=3, core=True),
        Tool("list_anomalies", "analytics", "Warnings the detectors recorded for the vessel (spoofing jumps, AIS "
             "gaps, loitering, rendezvous, identity changes) and the types not recorded.", NoArgs, _an_anoms),
        Tool("get_ais_gaps", "analytics", "Count and length of reception gaps in the track. Use when the summary "
             "shows gaps or the question is about going dark.", NoArgs, _an_gaps),
        Tool("get_risk_score", "analytics", "The latest fused risk score and its main drivers. Use for risk "
             "questions or when warnings were found.", NoArgs, _an_risk),
    ],
    "route_intelligence": [
        Tool("inspect_trajectory", "route_intelligence", "Shape of the track: straightness, stops in port and at "
             "sea, last fix. Always first.", NoArgs, _ro_inspect, cost=2, core=True),
        Tool("query_port_calls", "route_intelligence", "Port calls in the window. Use when the vessel stopped in "
             "port or the question is about ports, route or diversion.", NoArgs, _ro_calls),
        Tool("declared_destinations", "route_intelligence", "Destinations broadcast by the crew. Use for route, "
             "diversion or destination questions.", NoArgs, _ro_dest),
        Tool("lane_deviation", "route_intelligence", "Distance of the last fix from usual same-direction traffic. "
             "Use for diversion or off-course questions, or a track that bends.", NoArgs, _ro_lane),
        Tool("find_nearby_vessels", "route_intelligence", "Other ships that reported within radius_nm of a point "
             "during a time span. Use on a stop at sea to check for a ship-to-ship transfer (copy lat, lon, start, "
             "end from that stop).", NearbyArgs, _nearby, cost=2),
        Tool("list_close_encounters", "route_intelligence", "Rendezvous and collision-risk findings involving the "
             "vessel. Use for meeting, transfer or near-miss questions, or after a stop at sea.", NoArgs, _ro_enc),
    ],
    "fleet": [
        Tool("count_traffic", "fleet", "How many ships in scope were active, with a breakdown. Always first.",
             NoArgs, _fleet_tool("traffic"), cost=2, core=True),
        Tool("list_warnings", "fleet", "Warnings recorded for ships in scope, by type, with the ships involved.",
             NoArgs, _fleet_tool("anomalies"), cost=3),
        Tool("risk_levels", "fleet", "How many ships in scope are rated high or critical risk, and which.",
             NoArgs, _fleet_tool("risk"), cost=2),
        Tool("port_arrivals", "fleet", "Port arrivals in scope, by port.", NoArgs, _fleet_tool("ports"), cost=2),
        Tool("speed_extremes", "fleet", "Fastest or slowest ships in scope from their reported speeds.", NoArgs,
             _fleet_tool("speed"), cost=2),
    ],
}
FLEET_INTENT_TOOL = {"anomalies": "list_warnings", "risk": "risk_levels", "ports": "port_arrivals",
                     "speed": "speed_extremes"}


def tool_catalog() -> dict[str, list[dict[str, Any]]]:
    """Tool descriptions for the API / Agents tab."""
    return {a: [{"name": t.name, "doc": t.doc, "signature": t.signature(), "cost": t.cost, "core": t.core}
                for t in ts] for a, ts in TOOLS.items()}


# -- the rule policy (fallback reasoner and guardrails) ------------------------------------------
Decision = tuple[str, str, dict[str, Any]]  # thought, action, args


def _obs(steps: list[dict[str, Any]], tool: str) -> dict[str, Any] | None:
    for s in steps:
        if s["action"] == tool and s.get("observation") is not None:
            return s["observation"]  # type: ignore[no-any-return]
    return None


def _done(steps: list[dict[str, Any]]) -> set[str]:
    return {s["action"] for s in steps if s.get("observation") is not None}


def rule_options(agent: str, ctx: Ctx, steps: list[dict[str, Any]]) -> list[tuple[Decision, bool]]:
    """Every step the policy wants next, in order, each marked ``required`` (a guardrail) or not."""
    done, f = _done(steps), set(ctx.focus)
    broad = not f  # no specific topic: a thorough default
    out: list[tuple[Decision, bool]] = []

    def want(cond: bool, thought: str, action: str, args: dict[str, Any] | None = None, required: bool = False) -> None:
        if cond and action not in done:
            out.append(((thought, action, args or {}), required))

    if agent == "data_quality":
        o = _obs(steps, "count_positions") or {}
        silence = o.get("longest_silence_min") or 0
        want(True, "Identity anchors every other finding, so read what the ship broadcasts.", "get_identity",
             required=True)
        want(o.get("fixes", 0) == 0 or silence > 10 or "ais_gap" in f or broad,
             f"Longest silence is {silence} min; check whether AquaTrace itself was down before blaming the ship."
             if silence else "Check whether AquaTrace was receiving data at all in the window.",
             "check_feed_outages", required="ais_gap" in f)
    elif agent == "analytics":
        o = _obs(steps, "trajectory_summary") or {}
        want(True, "Recorded warnings are the core evidence for any question about a ship's behaviour.",
             "list_anomalies", required=True)
        want((o.get("ais_gaps") or 0) > 0 or "ais_gap" in f or broad,
             f"The track has {o.get('ais_gaps', 0)} reception gap(s); count and size them.", "get_ais_gaps",
             required="ais_gap" in f)
        a = _obs(steps, "list_anomalies") or {}
        want("risk" in f or broad or bool(a.get("anomalies")),
             "Warnings were found or risk was asked about: read the fused risk score." if a.get("anomalies")
             else "The question is about risk: read the fused risk score.", "get_risk_score", required="risk" in f)
    elif agent == "route_intelligence":
        o = _obs(steps, "inspect_trajectory") or {}
        sea = o.get("stops_at_sea") or []
        if sea:
            s = max(sea, key=lambda x: x.get("duration_min") or 0)
            want(True, f"Stopped at sea for {s['duration_min']} min at {s['lat']}, {s['lon']}: check for another "
                       "ship alongside (possible ship-to-ship transfer).", "find_nearby_vessels",
                 {"lat": s["lat"], "lon": s["lon"], "start": s["start"], "end": s["end"], "radius_nm": 1.0},
                 required=bool(f & {"rendezvous", "collision"}) or broad)
        want(bool(o.get("stops_in_port")) or bool(f & {"port_call", "route"}) or broad,
             "It stopped in port or the question is about its route: list the port calls.", "query_port_calls",
             required="port_call" in f)
        want(bool(f & {"route", "identity"}) or broad, "Read the destination the crew declared.",
             "declared_destinations", required="route" in f)
        straight = o.get("straightness_index")
        want("route" in f or broad or (straight is not None and straight < 0.8),
             "Measure how far it is from usual lanes" + (f" (track straightness {straight})." if straight is not None
                                                          else "."), "lane_deviation", required="route" in f)
        want(bool(f & {"rendezvous", "collision"}) or bool(sea) or broad,
             "Check recorded close encounters with other ships.", "list_close_encounters",
             required=bool(f & {"rendezvous", "collision"}))
    elif agent == "fleet":
        s = ctx.scope or {}
        for intent in s.get("intents", []):
            t = FLEET_INTENT_TOOL.get(intent)
            if t:
                want(True, f"The question asks about {intent}.", t, required=True)
    return out


def core_tool(agent: str, ctx: Ctx) -> Tool | None:
    """The inspection every later choice builds on. Fleet questions about speed, risk or ports alone
    need no traffic count first."""
    core = next(t for t in TOOLS[agent] if t.core)
    if agent == "fleet" and not {"traffic", "anomalies"} & set((ctx.scope or {}).get("intents", [])):
        return None
    return core


def rule_decide(agent: str, ctx: Ctx, steps: list[dict[str, Any]]) -> Decision:
    core = core_tool(agent, ctx)
    if core and core.name not in _done(steps):
        return ("Start with the core inspection; every later choice depends on it.", core.name, {})
    opts = rule_options(agent, ctx, steps)
    if opts:
        return opts[0][0]
    if agent == "route_intelligence":
        o = _obs(steps, "inspect_trajectory") or {}
        return (f"Track straightness {o.get('straightness_index')}, no stop at sea needing a check: nothing more "
                "to look at for this question.", "finish", {})
    return ("Everything this question needs from my tools is gathered.", "finish", {})


def required_missing(agent: str, ctx: Ctx, steps: list[dict[str, Any]]) -> Decision | None:
    for d, req in rule_options(agent, ctx, steps):
        if req:
            return d
    return None


# -- the language-model reasoner ------------------------------------------------------------------
SYSTEM = """You are the {agent} specialist of a maritime investigation system. You answer part of an
analyst's question by calling read-only database tools, one at a time. After each call you see what it
returned. Call a tool only if its result can change the answer; finish as soon as the question is covered.

Tools you have not called yet:
{tools}

Reply with JSON only: {{"thought": "<one short sentence: why this step>", "action": "<tool name or finish>",
"args": {{...}}}}. Never call a tool you already called with the same arguments."""


def _llm() -> Any:
    from ship_analytics.llm import LLMProvider

    return LLMProvider()


def remaining(agent: str, steps: list[dict[str, Any]]) -> list[Tool]:
    """Tools still worth offering: each is called once, except the point check, which takes arguments."""
    done = _done(steps)
    return [t for t in TOOLS[agent] if t.name not in done or t.name == "find_nearby_vessels"]


async def llm_decide(agent: str, ctx: Ctx, steps: list[dict[str, Any]], llm: Any) -> Decision:
    tools_txt = "\n".join(f"- {t.signature()}: {t.doc}" for t in remaining(agent, steps)) or "(none left)"
    who = (f"{ctx.vessel.get('name') or 'unnamed'} (MMSI {ctx.vessel['mmsi']})" if ctx.vessel else
           "the ships in scope: " + fleet.scope_desc(ctx.scope or {"regions": [], "classes": []}))
    history = [{"tool": s["action"], "args": s.get("args") or {}, "returned": s.get("observation")}
               for s in steps if s.get("observation") is not None]
    user = (f"Question: {ctx.question or 'General investigation of the vessel.'}\n"
            f"Subject: {who}\nWindow: {ctx.start.isoformat()} to {ctx.end.isoformat()}\n"
            + (f"Other agents found: {' '.join(ctx.notes)}\n" if ctx.notes else "")
            + f"Calls so far:\n{json.dumps(history, default=str)[:3500]}\n\nNext step?")
    raw = await asyncio.wait_for(asyncio.to_thread(llm.chat, SYSTEM.format(agent=agent, tools=tools_txt), user, 0.1,
                                                   True), LLM_DECISION_TIMEOUT_S)
    d = json.loads(raw)
    action = str(d.get("action") or "").strip()
    args = d.get("args") if isinstance(d.get("args"), dict) else {}
    return str(d.get("thought") or "").strip()[:300] or "(no thought given)", action, args


# -- the loop ---------------------------------------------------------------------------------------
def reasoner_mode() -> str:
    return "rules" if os.environ.get("AGENT_REASONER", "llm").lower() in ("rules", "off", "0", "false") else "llm"


async def _execute(tool: Tool, ctx: Ctx, args: dict[str, Any]) -> tuple[dict[str, Any], list[EvidenceItem],
                                                                        list[dict[str, Any]]]:
    parsed = tool.args.model_validate(args)
    res = await tool.run(ctx, parsed)
    items, rejected = [], []
    for d in res["claims"]:
        try:
            items.append(from_draft(d, tool_args=parsed.model_dump()))
        except ValidationError as exc:
            rejected.append({"tool": tool.name, "statement": d.get("text"), "reason": str(exc).splitlines()[-1][:300]})
    return res, items, rejected


async def run_specialist(agent: str, ctx: Ctx, quota: Quota, llm: Any | None = None,
                         mode: str | None = None) -> dict[str, Any]:
    """The budgeted Thought -> Tool call -> Observation loop for one specialist on one task."""
    t0 = time.perf_counter()
    by_name = {t.name: t for t in TOOLS[agent]}
    mode = mode or reasoner_mode()
    use_llm = mode == "llm"
    steps: list[dict[str, Any]] = []
    evidence: list[EvidenceItem] = []
    rejected: list[dict[str, Any]] = []
    facts: dict[str, Any] = {}
    stop = "step limit reached"
    llm_note = None
    called: set[str] = set()
    while len([s for s in steps if s.get("observation") is not None]) < MAX_STEPS:
        ts = time.perf_counter()
        by = "rules"
        core = core_tool(agent, ctx)
        if core and core.name not in _done(steps):
            thought, action, args = rule_decide(agent, ctx, steps)
        elif use_llm and len([s for s in steps if s.get("rejected") and s["by"] == "llm"]) >= MAX_MODEL_REJECTIONS:
            use_llm = False
            llm_note = f"the model proposed {MAX_MODEL_REJECTIONS} invalid steps; rule policy used from here"
            thought, action, args = rule_decide(agent, ctx, steps)
            by = "rules (model step rejected)"
        elif use_llm and len([s for s in steps if s["by"] == "llm"]) >= MAX_MODEL_DECISIONS:
            use_llm = False
            llm_note = f"model decision budget ({MAX_MODEL_DECISIONS}) used; rule policy completed the loop"
            thought, action, args = rule_decide(agent, ctx, steps)
            by = "rules (model step rejected)"
        elif use_llm and reasoner_breaker.allow():
            try:
                llm = llm or _llm()
                thought, action, args = await llm_decide(agent, ctx, steps, llm)
                reasoner_breaker.success()
                by = "llm"
                problem = None
                if action != "finish" and action not in by_name:
                    problem = f"unknown tool {action!r}"
                elif action != "finish":
                    try:
                        args = by_name[action].args.model_validate(args).model_dump()
                    except ValidationError as exc:
                        problem = f"bad arguments for {action}: {str(exc).splitlines()[-1][:120]}"
                    if not problem and f"{action}:{json.dumps(args, sort_keys=True, default=str)}" in called:
                        problem = f"{action} was already called with these arguments"
                if problem:
                    steps.append({"n": len(steps) + 1, "by": "llm", "thought": thought, "action": action,
                                  "args": args, "observation": None, "rejected": problem,
                                  "ms": round((time.perf_counter() - ts) * 1000)})
                    thought, action, args = rule_decide(agent, ctx, steps)
                    by = "rules (model step rejected)"
                elif action == "finish":
                    must = required_missing(agent, ctx, steps)
                    if must:
                        steps.append({"n": len(steps) + 1, "by": "llm", "thought": thought, "action": "finish",
                                      "args": {}, "observation": None,
                                      "rejected": "finished before a check this question requires",
                                      "ms": round((time.perf_counter() - ts) * 1000)})
                        thought, action, args = must
                        by = "guardrail"
            except Exception as exc:  # model down, timed out or unparsable: the rule policy takes over
                reasoner_breaker.failure()
                use_llm = False
                llm_note = f"language model unavailable ({type(exc).__name__}); rule policy used from here"
                thought, action, args = rule_decide(agent, ctx, steps)
                by = "rules (model unavailable)"
        else:
            thought, action, args = rule_decide(agent, ctx, steps)
        if action == "finish":
            steps.append({"n": len(steps) + 1, "by": by, "thought": thought, "action": "finish", "args": {},
                          "observation": None, "ms": round((time.perf_counter() - ts) * 1000)})
            stop = "finished"
            break
        tool = by_name[action]
        try:
            quota.take(tool.cost)
        except QuotaExceeded as exc:
            steps.append({"n": len(steps) + 1, "by": by, "thought": thought, "action": action, "args": args,
                          "observation": None, "rejected": str(exc), "ms": 0})
            stop = f"tool-call quota reached ({quota.used}/{quota.max_tool_calls}); passing on what was gathered"
            break
        called.add(f"{action}:{json.dumps(args, sort_keys=True, default=str)}")
        _emit(ctx, {"n": len(steps) + 1, "by": by, "thought": thought, "action": action, "args": args,
                    "state": "running"})
        res, items, bad = await _execute(tool, ctx, args)
        evidence += items
        rejected += bad
        facts = tools.merge([{"claims": [], "facts": facts}, res])["facts"]
        steps.append({"n": len(steps) + 1, "by": by, "thought": thought, "action": action, "args": args,
                      "observation": res["observation"], "evidence": len(items),
                      "ms": round((time.perf_counter() - ts) * 1000)})
        _emit(ctx, {**{k: v for k, v in steps[-1].items() if k != "observation"}, "state": "done"})
    return {"evidence": [e.model_dump() for e in evidence], "facts": facts, "steps": steps,
            "reasoner": "llm" if mode == "llm" else "rules", "reasoner_note": llm_note, "stop_reason": stop,
            "rejected": rejected, "tool_calls": quota.used, "ms": round((time.perf_counter() - t0) * 1000)}


async def run_tool(agent: str, ctx: Ctx, quota: Quota, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    """A single tool call, for re-queries after a validation failure."""
    tool = {t.name: t for t in TOOLS[agent]}[tool_name]
    quota.take(tool.cost)
    res, items, bad = await _execute(tool, ctx, args)
    return {"evidence": [e.model_dump() for e in items], "facts": res["facts"], "rejected": bad,
            "observation": res["observation"]}
