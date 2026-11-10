"""The investigation pipeline: ten agents talking only through signed messages on an EventBus.

Vessel questions (an MMSI, IMO or ship name):
Orchestrator -> Data Quality, Analytics/Prediction, Route Intelligence (in parallel)
             -> Investigation (draft report from claims) -> Explainability -> Validator -> Reporting

Fleet questions (an area, a type of ship, a topic, or anything without a named vessel):
Orchestrator -> Planner (reads the question into a scope) -> Fleet (traffic, warnings, risk, ports)
             -> Investigation -> Explainability -> Validator -> Reporting

The bus is the in-process ``EventBus`` (``services/realtime/bus.py``); topics are
``agent.<name>``. Replacing it with Kafka/Redis means implementing ``publish``/``subscribe``.
Each agent verifies every envelope (signature, freshness, replay, allow-list), runs under a
timeout and a tool-call quota, and every message is traced and written to the hash-chained
``audit_log`` (payload digest, not payload).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row

from analytics.places import PlaceIndex
from investigation import fleet, tools
from investigation.claims import Claim, ClaimBook, ungrounded_numbers
from investigation.plain import plain_answer
from investigation.security import (
    AGENT_QUOTAS,
    AGENT_TIMEOUT_S,
    CircuitBreaker,
    Envelope,
    Quota,
    SecurityError,
    Verifier,
    agent_key,
    master_secret,
    sign,
)
from investigation.validator import validate
from services.realtime.bus import InProcessEventBus, Subscription

SPANS = {"1h": 3600, "6h": 21600, "24h": 86400, "7d": 7 * 86400}
FOCUS_WORDS = {
    "ais_gap": ("dark", "gap", "silent", "switched off", "transponder", "disappear"),
    "rendezvous": ("meet", "rendezvous", "transfer", "ship-to-ship", "sts", "alongside"),
    "speed": ("speed", "fast", "knots"),
    "port_call": ("port", "call", "berth", "anchor", "visit"),
    "risk": ("risk", "suspicious", "danger", "threat"),
    "identity": ("name", "identity", "imo", "flag"),
    "spoofing": ("spoof", "fake", "false position", "jump", "teleport", "manipulat"),
    "collision": ("collision", "collide", "near miss", "near-miss", "close call", "cpa"),
    "route": ("route", "path", "divert", "diversion", "deviat", "off course", "lane", "destination", "heading to",
              "bound for", "where is it going", "where was it going", "going to"),
}
llm_breaker = CircuitBreaker(threshold=2, cooldown_s=300)

Handler = Callable[[Envelope, "Runtime"], Awaitable[dict[str, Any]]]


class Runtime:
    """Hosts the agents for one investigation: signing, delivery, verification, quotas, trace."""

    def __init__(self, dsn: str, investigation_id: str, bus: InProcessEventBus | None = None) -> None:
        self.dsn = dsn
        self.inv = investigation_id
        self.bus = bus or InProcessEventBus()
        self.master = master_secret()
        self.verifier = Verifier(self.master)
        self.trace: list[dict[str, Any]] = []
        self.quotas = {a: Quota(q) for a, q in AGENT_QUOTAS.items()}
        self.handlers: dict[str, Handler] = {}
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self.places: PlaceIndex | None = None

    async def conn(self) -> psycopg.AsyncConnection[dict[str, Any]]:
        return await psycopg.AsyncConnection.connect(self.dsn, autocommit=True, row_factory=dict_row)

    def register(self, name: str, handler: Handler) -> None:
        self.handlers[name] = handler
        sub = self.bus.subscribe(f"agent.{name}", maxsize=100)
        self._tasks.append(asyncio.create_task(self._serve(name, sub)))

    async def start(self) -> None:
        """The orchestrator's inbox: replies from the specialist agents."""
        sub = self.bus.subscribe("agent.orchestrator", maxsize=100)
        self._tasks.append(asyncio.create_task(self._replies(sub)))

    async def _audit(self, env: Envelope, status: str) -> None:
        try:
            async with await self.conn() as c:
                await c.execute("INSERT INTO audit_log (actor, action, entity, entity_id, details) VALUES (%s, %s, %s, %s, %s)",
                                (f"agent:{env.sender}", f"agent.{env.kind}", "investigation", self.inv,
                                 json.dumps({"to": env.recipient, "msg": env.id, "payload_sha256": env.payload_sha256(),
                                             "status": status})))
        except psycopg.Error:
            pass  # auditing must not take the pipeline down; failures are visible in the trace

    async def send(self, sender: str, recipient: str, kind: str, payload: dict[str, Any],
                   reply_to: str | None = None) -> Envelope:
        env = sign(Envelope(sender, recipient, kind, self.inv, payload, reply_to),
                   agent_key(self.master, sender))
        self.trace.append({"id": env.id, "ts": datetime.fromtimestamp(env.ts, UTC).isoformat(), "from": sender,
                           "to": recipient, "kind": kind, "payload_sha256": env.payload_sha256()})
        await self._audit(env, "sent")
        await self.bus.publish(f"agent.{recipient}", {"env": env})
        return env

    async def request(self, recipient: str, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        env = await self.send("orchestrator", recipient, kind, payload)
        self._pending[env.id] = fut
        return await asyncio.wait_for(fut, AGENT_TIMEOUT_S[recipient] + 5)

    async def _replies(self, sub: Subscription) -> None:
        while True:
            item = await sub.get()
            if item is None:
                continue
            env: Envelope = item[1]["env"]
            try:
                self.verifier.verify(env, "orchestrator")
            except SecurityError as exc:
                self.trace.append({"id": env.id, "rejected": str(exc)})
                continue
            fut = self._pending.pop(env.reply_to or "", None)
            if fut and not fut.done():
                if "error" in env.payload:
                    fut.set_exception(RuntimeError(f"{env.sender}: {env.payload['error']}"))
                else:
                    fut.set_result(env.payload)

    async def _serve(self, name: str, sub: Subscription) -> None:
        while True:
            item = await sub.get()
            if item is None:
                continue
            env: Envelope = item[1]["env"]
            t0 = time.perf_counter()
            try:
                self.verifier.verify(env, name)
                result = await asyncio.wait_for(self.handlers[name](env, self), AGENT_TIMEOUT_S[name])
            except SecurityError as exc:
                self.trace.append({"id": env.id, "agent": name, "rejected": str(exc)})
                await self._audit(env, f"rejected: {exc}")
                continue  # never answer an unverified message
            except Exception as exc:  # report failures back; the orchestrator decides
                result = {"error": f"{type(exc).__name__}: {exc}"[:500]}
            self.trace.append({"id": env.id, "agent": name, "duration_ms": round((time.perf_counter() - t0) * 1000, 1),
                               "tool_calls": self.quotas[name].used, "error": result.get("error")})
            await self.send(name, "orchestrator", "result", result, reply_to=env.id)

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


# -- specialist agents --------------------------------------------------------------------------
async def data_quality_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    p = env.payload
    rt.quotas["data_quality"].take()
    async with await rt.conn() as c:
        return await tools.data_quality(c, p["vessel"], datetime.fromisoformat(p["start"]),
                                        datetime.fromisoformat(p["end"]))


async def analytics_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    p = env.payload
    rt.quotas["analytics"].take(3)
    async with await rt.conn() as c:
        if rt.places is None:
            rt.places = await PlaceIndex.load(c)
        return await tools.analytics(c, p["vessel"], p["window"], datetime.fromisoformat(p["end"]), rt.places)


async def route_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    p = env.payload
    rt.quotas["route_intelligence"].take(4)
    async with await rt.conn() as c:
        return await tools.route_intelligence(c, p["vessel"], datetime.fromisoformat(p["start"]),
                                              datetime.fromisoformat(p["end"]))


async def answer_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    """LLM-written direct answer from the verified claims, checked for grounding before release."""
    from investigation import answer as answer_mod

    rt.quotas["answer"].take(2)
    return await answer_mod.answer(env.payload.get("question"), env.payload["report"])


async def run_answer(dsn: str, investigation_id: str, question: str | None, report: dict[str, Any]) -> dict[str, Any]:
    """Run only the answer agent, through the same signed bus and audit log as the rest of the pipeline."""
    rt = Runtime(dsn, investigation_id)
    rt.register("answer", answer_agent)
    await rt.start()
    try:
        result = await rt.request("answer", "answer", {"question": question, "report": report})
        return {**result, "trace": rt.trace}
    finally:
        await rt.stop()


async def planner_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    """Read a fleet question into a scope: regions, ship types, warning types, topics and time window."""
    p = env.payload
    rt.quotas["planner"].take()
    async with await rt.conn() as c:
        return (await fleet.plan(c, p.get("question"), p["window"])).to_dict()


async def fleet_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    p = env.payload
    rt.quotas["fleet"].take(len(p["scope"]["intents"]) * 3)
    async with await rt.conn() as c:
        return await fleet.assess(c, p["scope"], datetime.fromisoformat(p["start"]), datetime.fromisoformat(p["end"]))


def focus_of(question: str | None) -> list[str]:
    q = (question or "").lower()
    return [k for k, words in FOCUS_WORDS.items() if any(w in q for w in words)]


SECTION_ORDER = ["identity", "data_quality", "traffic", "movement", "route", "anomalies", "risk", "ports"]
SECTION_TITLE = {"identity": "Identity", "data_quality": "Data quality and coverage", "traffic": "Traffic",
                 "movement": "Movement", "route": "Route intelligence", "anomalies": "Anomalies", "risk": "Risk",
                 "ports": "Port activity", "answer": "Answer"}
FOCUS_KINDS = {"ais_gap": ("ais gap", "gap", "reception gaps", "outage"), "rendezvous": ("rendezvous", "encounter"),
               "speed": ("speed",), "port_call": ("port call", "stops"), "risk": ("risk",),
               "identity": ("name", "imo", "identity", "destination"),
               "spoofing": ("position_jump", "position jump", "mmsi_collision", "imo_conflict", "identity_change",
                            "implausible position jumps", "identity change"),
               "collision": ("collision_risk", "collision risk"),
               "route": ("destination", "same-direction traffic", "port call", "close-encounter")}


async def investigation_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    """Assemble specialist claims into a draft report. Every sentence is a claim; nothing is added."""
    p = env.payload
    book = ClaimBook()
    for v in p["vessels"]:
        for part in v["parts"]:
            for d in part["claims"]:
                book.add(d["kind"], d["text"], d["value"], d["verify"], d["source"], d["section"],
                         d.get("evidence_ids"))
    focus = focus_of(p.get("question"))
    if p.get("mode") == "fleet":  # every fleet claim was chosen for the question
        answer_ids = [c.id for c in book.claims]
    else:
        answer_ids = [c.id for c in book.claims if any(w in c.text.lower() for f in focus for w in FOCUS_KINDS[f])]
    template = " ".join(f"{c.text} [{c.id}]" for c in book.claims if c.id in answer_ids[:8]) or \
        "No claim matches the question's focus; see the sections below."
    narrative, narrative_source = template, "template (claim sentences verbatim)"
    if os.environ.get("INVESTIGATION_LLM", "off") != "off" and llm_breaker.allow():
        rt.quotas["investigation"].take()
        try:
            from ship_analytics.llm import LLMProvider

            text = await asyncio.to_thread(LLMProvider().chat, (
                "Summarise the claims for an analyst in <= 120 words. Use ONLY facts in the claims, cite every "
                "sentence with its claim id in brackets like [C3], and do not introduce any number, time or "
                "position that is not in a claim."), json.dumps([{"id": c.id, "text": c.text} for c in book.claims]))
            llm_breaker.success()
            bad = ungrounded_numbers(text, book.claims)
            if bad:
                narrative_source = f"template (LLM summary rejected: ungrounded numbers {sorted(bad)[:5]})"
            else:
                narrative, narrative_source = text.strip(), "LLM summary, every number checked against claims"
        except Exception as exc:  # LLM is optional
            llm_breaker.failure()
            narrative_source = f"template (LLM unavailable: {type(exc).__name__}; breaker {llm_breaker.state})"
    return {"claims": [c.to_dict() for c in book.claims], "focus": focus, "answer_claim_ids": answer_ids,
            "narrative": narrative, "narrative_source": narrative_source}


async def explainability_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    """Attach 'why' explanations to anomaly / risk / model claims from their own evidence (no new facts)."""
    claims = [Claim.from_dict(c) for c in env.payload["claims"]]
    by_anomaly = {a["id"]: a for v in env.payload["facts"] for a in v["analytics"]["anomalies"]}
    for c in claims:
        if c.kind == "anomaly":
            a = by_anomaly.get(c.value["id"])
            if a:
                ev = a["evidence"]
                c.explanation = f"Rule/model: {a['method']}. Criterion: {ev.get('rule', 'see evidence')}."
        elif c.kind == "risk":
            c.explanation = ("Weighted noisy-OR of rule findings and model signals; each contribution is listed in "
                             "GET /api/v1/vessels/{mmsi}/risk.")
        elif c.kind == "model_output":
            c.explanation = f"Model output from {c.source.get('model')}; re-scored by the validator."
        elif c.kind == "absence":
            c.explanation = "Absence is a database count of zero over the same window, re-counted by the validator."
    return {"claims": [c.to_dict() for c in claims]}


async def validator_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    claims = [Claim.from_dict(c) for c in env.payload["claims"]]
    rt.quotas["validator"].take(len(claims))
    async with await rt.conn() as c:
        return await validate(c, claims)


async def reporting_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    p = env.payload
    claims = {c["id"]: c for c in p["claims"]}
    vstat = {r["claim"]: r["status"] for r in p["validation"]["results"]}
    sections = []
    for sec in SECTION_ORDER:
        items = [c for c in p["claims"] if c["section"] == sec]
        if items:
            sections.append({"id": sec, "title": SECTION_TITLE[sec], "claim_ids": [c["id"] for c in items]})
    evidence = [{"claim": cid, "text": c["text"], "kind": c["kind"], "source": c["source"],
                 "evidence_ids": c["evidence_ids"], "explanation": c.get("explanation"),
                 "validation": vstat.get(cid, "missing")} for cid, c in claims.items()]
    return {"title": p["title"], "question": p.get("question"), "window": p["window"],
            "answer": {"focus": p["focus"], "claim_ids": p["answer_claim_ids"], "narrative": p["narrative"],
                       "narrative_source": p["narrative_source"]},
            "plain": fleet.fleet_plain(p["claims"], p["scope"], p["window"]["name"]) if p.get("mode") == "fleet"
            else plain_answer(p["claims"], p["focus"], p["window"]["name"]),
            "mode": p.get("mode", "vessel"), "scope": p.get("scope"),
            "sections": sections, "claims": p["claims"], "evidence_table": evidence,
            "validation_status": p["validation"]["status"], "validation_counts": p["validation"]["counts"]}


AGENTS: dict[str, Handler] = {
    "planner": planner_agent, "fleet": fleet_agent, "data_quality": data_quality_agent, "analytics": analytics_agent, "route_intelligence": route_agent,
    "investigation": investigation_agent, "explainability": explainability_agent, "validator": validator_agent,
    "reporting": reporting_agent,
}


# -- orchestrator -----------------------------------------------------------------------------
def route(question: str | None, mmsi: list[int] | None) -> str:
    """'vessel' when the request names ships (MMSIs, an IMO, a quoted name) or has no area, ship-type
    or plural wording, in which case the question is tried as a ship name first and falls back to a
    fleet answer when no ship matches; 'fleet' for questions about an area or a group of ships."""
    q = question or ""
    if mmsi or tools.MMSI_RE.search(q) or tools.IMO_RE.search(q) or tools.QUOTED_RE.search(q):
        return "vessel"
    return "fleet" if fleet.is_fleet_question(q) else "vessel"


async def _fleet_investigation(rt: Runtime, question: str | None, window: str, end: datetime,
                               near_names: list[str] | None = None) -> dict[str, Any]:
    scope = await rt.request("planner", "plan", {"question": question, "window": window})
    if scope.get("unsupported"):  # say so plainly instead of answering a different question
        return {"status": "unanswered", "report": fleet.unanswered_report(question, scope), "trace": rt.trace,
                "mmsi": [], "error": scope["unsupported"]}
    if near_names:
        scope["reading"].append("No ship matched the question by name; if you meant one, put its name in quotes "
                                "or give its MMSI. Close names: " + ", ".join(near_names) + ".")
    start = end - timedelta(seconds=SPANS[scope["window"]])
    found = await rt.request("fleet", "assess", {"scope": scope, "start": start.isoformat(), "end": end.isoformat()})
    parts = [{"vessel": None, "parts": [found], "facts": found["facts"]}]
    draft = await rt.request("investigation", "draft", {"question": question, "vessels": parts, "mode": "fleet"})
    explained = await rt.request("explainability", "explain",
                                 {"claims": draft["claims"], "facts": [p["facts"] for p in parts]})
    validation = await rt.request("validator", "validate", {"claims": explained["claims"]})
    desc = fleet.scope_desc(scope)
    report = await rt.request("reporting", "render", {
        "title": f"Fleet question: {desc[0].upper()}{desc[1:]}", "question": question,
        "window": {"name": scope["window"], "start": start.isoformat(), "end": end.isoformat()},
        "claims": explained["claims"], "validation": validation, "focus": draft["focus"],
        "answer_claim_ids": draft["answer_claim_ids"], "narrative": draft["narrative"],
        "narrative_source": draft["narrative_source"], "mode": "fleet", "scope": scope})
    report["resolution"] = {"method": "fleet question: " + " ".join(scope["reading"]), "vessels": []}
    return {"status": validation["status"], "report": report, "validation": validation, "trace": rt.trace, "mmsi": []}


async def run_investigation(dsn: str, investigation_id: str, question: str | None, mmsi: list[int] | None,
                            window: str = "24h", end: datetime | None = None) -> dict[str, Any]:
    rt = Runtime(dsn, investigation_id)
    for name, h in AGENTS.items():
        rt.register(name, h)
    await rt.start()
    try:
        async with await rt.conn() as c:
            rt.quotas["orchestrator"].take()
            end = end or (await (await c.execute("SELECT date_trunc('second', now()) AS n")).fetchone() or {})["n"]
            target = {"vessels": [], "method": None, "ambiguous": []}
            if route(question, mmsi) == "vessel":
                target = await tools.resolve_vessels(c, question, mmsi)
        assert end is not None
        if not target["vessels"]:
            q = question or ""
            named = bool(mmsi or tools.MMSI_RE.search(q) or tools.IMO_RE.search(q) or tools.QUOTED_RE.search(q))
            if named:
                return {"status": "failed", "error": "could not identify the vessel(s): give an MMSI or IMO"
                        + (f"; candidates: {target['ambiguous']}" if target["ambiguous"] else ""), "trace": rt.trace}
            # Ships whose name shares a whole word (4+ letters) with the question: "MAERSK" -> MAERSK SKARSTIND, ...
            words = set(re.findall(r"[A-Z0-9]{4,}", q.upper()))
            near = [f"{n} (MMSI {m})" for m, n in target["ambiguous"]
                    if words & set(re.findall(r"[A-Z0-9]{4,}", str(n).upper()))][:8]
            if near and not fleet.is_fleet_question(q):  # a ship was meant, but which one is unclear: ask
                reason = ("Several ships have a name like the one in the question, so it is unclear which one you "
                          "mean: " + ", ".join(near) + ". Ask again with its MMSI, or its full name in quotes.")
                return {"status": "unanswered", "trace": rt.trace, "mmsi": [], "error": reason,
                        "report": fleet.unanswered_report(question, {"unsupported": reason, "reading": []})}
            # No ship was named: answer for the whole fleet, and say which ship names came close.
            return await _fleet_investigation(rt, question, window, end, near)
        start = end - timedelta(seconds=SPANS[window])
        vessels = []
        for v in target["vessels"]:
            vjson = json.loads(json.dumps(v, default=str))
            base = {"vessel": vjson, "start": start.isoformat(), "end": end.isoformat(), "window": window}
            dq, an, ro = await asyncio.gather(rt.request("data_quality", "assess", base),
                                              rt.request("analytics", "assess", base),
                                              rt.request("route_intelligence", "assess", base))
            vessels.append({"vessel": vjson, "parts": [dq, an, ro],
                            "facts": {"data_quality": dq["facts"], "analytics": an["facts"], "route": ro["facts"]}})
        draft = await rt.request("investigation", "draft", {"question": question, "vessels": vessels})
        explained = await rt.request("explainability", "explain",
                                     {"claims": draft["claims"], "facts": [v["facts"] for v in vessels]})
        validation = await rt.request("validator", "validate", {"claims": explained["claims"]})
        names = ", ".join(f"{v['vessel']['name'] or 'unnamed'} (MMSI {v['vessel']['mmsi']})" for v in vessels)
        report = await rt.request("reporting", "render", {
            "title": f"Investigation: {names}", "question": question,
            "window": {"name": window, "start": start.isoformat(), "end": end.isoformat()},
            "claims": explained["claims"], "validation": validation, "focus": draft["focus"],
            "answer_claim_ids": draft["answer_claim_ids"], "narrative": draft["narrative"],
            "narrative_source": draft["narrative_source"]})
        report["resolution"] = {"method": target["method"], "vessels": [v["vessel"]["mmsi"] for v in vessels]}
        return {"status": validation["status"], "report": report, "validation": validation, "trace": rt.trace,
                "mmsi": [v["vessel"]["mmsi"] for v in vessels]}
    except Exception as exc:
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:500], "trace": rt.trace}
    finally:
        await rt.stop()
