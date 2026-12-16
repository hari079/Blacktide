"""The investigation pipeline: agents talking only through signed messages on an EventBus.

1. Plan. The Orchestrator resolves the ships named in the question, then the Planner writes a task DAG
   for it (local LLM, rule planner as fallback). The plan is validated with Pydantic (known agents,
   real vessel references, no cycles) and guardrails are applied before any message is signed.
2. Gather. The plan's waves run in parallel. Each specialist (Data quality, Analytics, Route
   intelligence, Fleet) is a budgeted Reason + Act loop over typed read-only tools
   (``investigation/react.py``) and returns typed ``EvidenceItem``s, never prose.
3. Draft, explain, validate. The Investigation agent turns evidence into numbered claims; the
   Validator re-executes each claim's registered query with its exact parameters.
4. Self-correct. A failed claim goes back (``validation_failed``) to the Investigation agent, which
   drops it if it is not needed for the answer or has the specialist that produced it re-run the
   tool (``requery``); the revised claims are validated again. At most ``MAX_RETRIES`` rounds, then
   anything still failing blocks the report.
5. Report, then the Answer agent writes the direct answer from verified claims only.

Investigations can also start without a question: a data agent's signed trigger (``triggers.py``)
asks the Orchestrator for an automatic brief on a vessel.

The bus is the in-process ``EventBus`` (``services/realtime/bus.py``); topics are ``agent.<name>``.
Each agent verifies every envelope (signature, freshness, replay, allow-list), runs under a timeout
and a tool-call quota, and every message is traced and written to the hash-chained ``audit_log``
(payload digest, not payload).
"""

from __future__ import annotations

import asyncio
import copy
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
from investigation import evidence as ev
from investigation import fleet, planning, react, tools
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
    "rendezvous": ("meet", "rendezvous", "transfer", "ship-to-ship", "sts", "alongside", "stop at sea",
                   "stopped at sea", "near other ships", "near other vessels", "close to other"),
    "speed": ("speed", "fast", "knots", "slow", "accelerat"),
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
        self.cache: dict[Any, Any] = {}  # trajectory payloads shared by the specialists of one run
        # Live progress, written to investigations.progress in the background (coalesced, ~4 writes/s).
        self.progress: dict[str, Any] = {"stage": "planning", "plan": None, "tasks": {}}
        self._progress_dirty = False
        self._flusher: asyncio.Task[None] | None = None

    def set_progress(self, **patch: Any) -> None:
        self.progress.update(patch)
        self._mark()

    def task_progress(self, tid: str | None, **patch: Any) -> None:
        if tid:
            self.progress["tasks"].setdefault(tid, {}).update(patch)
            self._mark()

    def _mark(self) -> None:
        self.progress["updated"] = datetime.now(UTC).isoformat()
        self._progress_dirty = True
        if self._flusher is None or self._flusher.done():
            self._flusher = asyncio.create_task(self._flush())

    async def _flush(self) -> None:
        while self._progress_dirty:
            self._progress_dirty = False
            await asyncio.sleep(0.25)
            snapshot = json.dumps(self.progress, default=str)
            try:
                async with await self.conn() as c:
                    await c.execute("UPDATE investigations SET progress = %s::jsonb WHERE id::text = %s",
                                    (snapshot, self.inv))
            except psycopg.Error:
                pass  # progress is for display; the run carries on without it

    async def flush_progress(self) -> None:
        if self._flusher and not self._flusher.done():
            await self._flusher
        self._progress_dirty = True
        await self._flush()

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




# -- specialist agents: budgeted Reason + Act loops over typed tools -----------------------------
MAX_RETRIES = 2  # validator -> investigation self-correction rounds before a report is blocked
SPECIALISTS = ("data_quality", "analytics", "route_intelligence", "fleet")
# Fleet claims name the fleet function that made them; the matching tool re-runs it.
FLEET_SOURCE_TOOL = {"traffic": "count_traffic", "anomalies": "list_warnings", "risk": "risk_levels",
                     "port_calls": "port_arrivals", "speed": "speed_extremes"}


def _dt(x: str) -> datetime:
    return datetime.fromisoformat(x)


def specialist(name: str) -> Handler:
    async def handler(env: Envelope, rt: Runtime) -> dict[str, Any]:
        p = env.payload
        async with await rt.conn() as c:
            task = p.get("task")
            ctx = react.Ctx(conn=c, question=p.get("question"), focus=p.get("focus") or [], start=_dt(p["start"]),
                            end=_dt(p["end"]), window=p["window"], vessel=p.get("vessel"), scope=p.get("scope"),
                            places=rt.places, cache=rt.cache, notes=p.get("notes") or [],
                            on_step=lambda s: rt.task_progress(task, step=s, steps=s["n"]))
            if env.kind == "requery":
                out = await react.run_tool(name, ctx, rt.quotas[name], p["tool"], p.get("args") or {})
            else:
                out = await react.run_specialist(name, ctx, rt.quotas[name])
            rt.places = rt.places or ctx.places
        return {**out, "task": p.get("task")}
    handler.__name__ = f"{name}_agent"
    return handler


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
    """``plan_dag``: write the task DAG for a question. ``plan``: read a fleet question into a scope."""
    p = env.payload
    rt.quotas["planner"].take()
    if env.kind == "plan_dag":
        r = await planning.make_plan(p.get("question"), p["vessels"], p["window"], bool(p.get("fleet_only")))
        return {"plan": r["plan"].model_dump(), "source": r["source"], "notes": r["notes"], "attempts": r["attempts"]}
    async with await rt.conn() as c:
        return (await fleet.plan(c, p.get("question"), p["window"], p.get("original"))).to_dict()


# "Where was MARIBO MAERSK going?", "where is it headed": the ship's name sits between the words.
ROUTE_RE = re.compile(r"\bwhere\b.{0,60}\b(going|go|headed|heading|bound|sailing)\b")


def focus_of(question: str | None) -> list[str]:
    q = (question or "").lower()
    out = [k for k, words in FOCUS_WORDS.items() if any(w in q for w in words)]
    if "route" not in out and ROUTE_RE.search(q):
        out.append("route")
    return out


SECTION_ORDER = ["identity", "data_quality", "traffic", "movement", "route", "anomalies", "risk", "ports"]
SECTION_TITLE = {"identity": "Identity", "data_quality": "Data quality and coverage", "traffic": "Traffic",
                 "movement": "Movement", "route": "Route intelligence", "anomalies": "Anomalies", "risk": "Risk",
                 "ports": "Port activity", "answer": "Answer"}
FOCUS_KINDS = {"ais_gap": ("ais gap", "gap", "reception gaps", "outage"),
               "rendezvous": ("rendezvous", "encounter", "reported within"),
               "speed": ("speed",), "port_call": ("port call", "stops"), "risk": ("risk",),
               "identity": ("name", "imo", "identity", "destination"),
               "spoofing": ("position_jump", "position jump", "mmsi_collision", "imo_conflict", "identity_change",
                            "implausible position jumps", "identity change"),
               "collision": ("collision_risk", "collision risk"),
               "route": ("destination", "same-direction traffic", "port call", "close-encounter")}


def _answer_ids(claims: list[Claim], focus: list[str]) -> list[str]:
    fleet_ids = {c.id for c in claims if c.source.get("agent") == "fleet"}  # every fleet claim was chosen for it
    ship = {c.id for c in claims if c.source.get("agent") != "fleet"
            and any(w in c.text.lower() for f in focus for w in FOCUS_KINDS[f])}
    return sorted(fleet_ids | ship, key=lambda x: int(x[1:]))


async def investigation_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    """Turns typed evidence into numbered claims, and triages and repairs claims the validator rejected."""
    if env.kind == "validation_failed":
        return _triage(env.payload)
    if env.kind == "revise":
        return _revise(env.payload)
    return await _draft(env.payload, rt)


async def _draft(p: dict[str, Any], rt: Runtime) -> dict[str, Any]:
    """Every claim is an accepted evidence item; nothing is added. Items that fail the schema are refused."""
    book = ClaimBook()
    rejected: list[dict[str, Any]] = []
    claim_tasks: dict[str, str] = {}
    for task in p["tasks"]:
        items, bad = ev.accept(task["evidence"])
        rejected += [{**b, "task": task["task"]} for b in bad]
        for it in items:
            claim_tasks[book.add_item(it).id] = task["task"]
    focus = focus_of(p.get("question"))
    answer_ids = _answer_ids(book.claims, focus)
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
            bad_n = ungrounded_numbers(text, book.claims)
            if bad_n:
                narrative_source = f"template (LLM summary rejected: ungrounded numbers {sorted(bad_n)[:5]})"
            else:
                narrative, narrative_source = text.strip(), "LLM summary, every number checked against claims"
        except Exception as exc:  # LLM is optional
            llm_breaker.failure()
            narrative_source = f"template (LLM unavailable: {type(exc).__name__}; breaker {llm_breaker.state})"
    return {"claims": [c.to_dict() for c in book.claims], "focus": focus, "answer_claim_ids": answer_ids,
            "narrative": narrative, "narrative_source": narrative_source, "rejected": rejected,
            "claim_tasks": claim_tasks}


def _triage(p: dict[str, Any]) -> dict[str, Any]:
    """For each claim the validator rejected: drop it, or have its specialist re-run the tool that made it.

    Unverifiable claims are dropped. A mismatch is re-queried first (live data may have moved on, e.g. late
    reports); on the last round a claim the answer does not rest on is dropped instead. A claim the answer
    rests on that cannot be corrected is kept, and blocks the report."""
    claims = {c["id"]: c for c in p["claims"]}
    answer_ids = set(p.get("answer_claim_ids") or [])
    last = p["attempt"] >= p.get("max_retries", MAX_RETRIES)
    out = []
    for f in p["failures"]:
        c = claims.get(f["claim"])
        if c is None:
            continue
        evd = c.get("evidence") or {}
        agent = evd.get("agent")
        src_tool = str(evd.get("tool") or "")
        tool = FLEET_SOURCE_TOOL.get(src_tool, src_tool) if agent == "fleet" else src_tool
        essential = c["id"] in answer_ids or c["kind"] in ("anomaly", "risk")
        d = {"claim": c["id"], "status": f["status"], "essential": essential, "agent": agent, "tool": tool,
             "args": evd.get("tool_args") or {}, "metric_name": evd.get("metric_name"),
             "sql_query_id": evd.get("sql_query_id"),
             "discrepancy": {"check": f.get("check"), "expected": f.get("expected"), "found": f.get("found"),
                             "reason": f.get("reason")}}
        if f["status"] == "unsupported":
            d.update(action="drop", why="no registered query can verify it")
        elif agent in SPECIALISTS and tool and (not last or essential):
            d.update(action="requery", why="re-run the tool that produced it; live data may have changed")
        elif not essential:
            d.update(action="drop", why="the answer does not rest on it")
        else:
            d.update(action="keep", why="the answer rests on it and it could not be corrected")
        out.append(d)
    return {"decisions": out}


def _revise(p: dict[str, Any]) -> dict[str, Any]:
    """Apply the decisions: remove dropped claims, replace re-queried ones by the fresh item for the same
    measurement (same id, new value). Fresh items pass the same schema check as any evidence."""
    by_id = {c["id"]: c for c in p["claims"]}
    for cid in p.get("drop") or []:
        by_id.pop(cid, None)
    changed, unresolved = [], []
    for cid, items in (p.get("replacements") or {}).items():
        old = by_id.get(cid)
        if not old or not old.get("evidence"):
            unresolved.append(cid)
            continue
        want = ev.EvidenceItem.model_validate(old["evidence"]).key
        ok, _ = ev.accept(items)
        match = next((i for i in ok if i.key == want), None)
        if match is None:
            unresolved.append(cid)
            continue
        by_id[cid] = Claim.from_evidence(cid, match).to_dict()
        changed.append(cid)
    return {"claims": [by_id[c["id"]] for c in p["claims"] if c["id"] in by_id], "changed": changed,
            "unresolved": unresolved}


async def explainability_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    """Attach 'why' explanations to anomaly / risk / model claims from their own evidence (no new facts)."""
    claims = [Claim.from_dict(c) for c in env.payload["claims"]]
    by_anomaly = {a["id"]: a for v in env.payload["facts"] for a in (v.get("analytics") or {}).get("anomalies", [])}
    for c in claims:
        if c.kind == "anomaly":
            a = by_anomaly.get(c.value["id"])
            if a:
                evd = a["evidence"]
                c.explanation = f"Rule/model: {a['method']}. Criterion: {evd.get('rule', 'see evidence')}."
        elif c.kind == "risk":
            c.explanation = ("Weighted noisy-OR of rule findings and model signals; each contribution is listed in "
                             "GET /api/v1/vessels/{mmsi}/risk.")
        elif c.kind == "model_output":
            c.explanation = f"Model output from {c.source.get('model')}; re-scored by the validator."
        elif c.kind == "absence":
            c.explanation = "Absence is a database count of zero over the same window, re-counted by the validator."
        elif c.verify.get("type") == "nearby_vessels":
            c.explanation = ("Distinct ships with a position report within the radius in the time span; the "
                             "validator recounts with its own distance query.")
    return {"claims": [c.to_dict() for c in claims]}


async def validator_agent(env: Envelope, rt: Runtime) -> dict[str, Any]:
    claims = [Claim.from_dict(c) for c in env.payload["claims"]]
    rt.quotas["validator"].take(len(claims))
    async with await rt.conn() as c:
        return await validate(c, claims)


def _glossary(*parts: dict[str, Any]) -> list[dict[str, Any]]:
    seen: dict[str, dict[str, Any]] = {}
    for p in parts:
        for g in p.get("glossary") or []:
            seen.setdefault(g["term"], g)
    return list(seen.values())


def build_plain(p: dict[str, Any]) -> dict[str, Any]:
    """Plain-language blocks: one per ship, one per fleet task."""
    claims, window = p["claims"], p["window"]["name"]
    ship = [c for c in claims if c["source"].get("agent") != "fleet"]
    plain: dict[str, Any] = (plain_answer(ship, p["focus"], window) if ship
                             else {"vessels": [], "glossary": [], "method": ""})
    tasks = p.get("claim_tasks") or {}
    fleets = []
    for fs in p.get("fleet_scopes") or []:
        mine = [c for c in claims if c["source"].get("agent") == "fleet" and tasks.get(c["id"]) == fs["task"]]
        fleets.append(fleet.fleet_plain(mine, fs["scope"], fs["scope"]["window"]))
    if fleets:
        plain["fleet"] = fleets[0]["fleet"]
        if len(fleets) > 1:
            plain["fleets"] = [f["fleet"] for f in fleets]
        plain["glossary"] = _glossary(plain, *fleets)
        plain["method"] = plain.get("method") or fleets[0].get("method", "")
    return plain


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
                 "metric_name": (c.get("evidence") or {}).get("metric_name"),
                 "sql_query_id": (c.get("evidence") or {}).get("sql_query_id"),
                 "confidence": (c.get("evidence") or {}).get("confidence"),
                 "validation": vstat.get(cid, "missing")} for cid, c in claims.items()]
    return {"title": p["title"], "question": p.get("question"), "window": p["window"],
            "answer": {"focus": p["focus"], "claim_ids": p["answer_claim_ids"], "narrative": p["narrative"],
                       "narrative_source": p["narrative_source"]},
            "plain": build_plain(p), "mode": p.get("mode", "vessel"), "scope": p.get("scope"),
            "sections": sections, "claims": p["claims"], "evidence_table": evidence,
            "validation_status": p["validation"]["status"], "validation_counts": p["validation"]["counts"],
            "plan": p.get("plan"), "agent_runs": p.get("agent_runs") or [], "repairs": p.get("repairs") or [],
            "rejected_evidence": p.get("rejected_evidence") or [], "origin": p.get("origin", "analyst"),
            "trigger": p.get("trigger")}


AGENTS: dict[str, Handler] = {
    "planner": planner_agent, **{s: specialist(s) for s in SPECIALISTS},
    "investigation": investigation_agent, "explainability": explainability_agent, "validator": validator_agent,
    "reporting": reporting_agent,
}


# -- orchestrator -----------------------------------------------------------------------------
def route(question: str | None, mmsi: list[int] | None) -> str:
    """'vessel' when the request names ships (MMSIs, an IMO, a quoted name) or has no area, ship-type
    or plural wording; 'fleet' for questions about an area or a group of ships. A fleet question can
    still name a ship in capitals ("Did LINDANGER divert, or is the North Sea fleet slowing?")."""
    q = question or ""
    if mmsi or tools.MMSI_RE.search(q) or tools.IMO_RE.search(q) or tools.QUOTED_RE.search(q):
        return "vessel"
    return "fleet" if fleet.is_fleet_question(q) else "vessel"


def summarize(results: dict[str, dict[str, Any]], rounds: list[dict[str, Any]]) -> dict[str, Any]:
    res = list(results.values())
    counts: dict[str, int] = {}
    for r in res:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    blocked = [r for r in res if r["status"] != "verified"]
    return {"status": "validated" if not blocked and res else "blocked", "counts": counts, "results": res,
            "blocking": blocked, "rounds": len(rounds),
            "method": "independent re-execution of each claim's registered query with its logged parameters "
                      "(own SQL; derived metrics recomputed from raw positions; model outputs re-scored); "
                      f"failed claims sent back for correction up to {MAX_RETRIES} times"}


def _names(vessels: list[dict[str, Any]]) -> str:
    return ", ".join(f"{v['name'] or 'unnamed'} (MMSI {v['mmsi']})" for v in vessels)


async def _resolve(rt: Runtime, question: str | None, mmsi: list[int] | None) -> tuple[datetime, dict[str, Any]]:
    async with await rt.conn() as c:
        rt.quotas["orchestrator"].take()
        end = (await (await c.execute("SELECT date_trunc('second', now()) AS n")).fetchone() or {})["n"]
        if route(question, mmsi) == "vessel":
            target = await tools.resolve_vessels(c, question, mmsi)
        else:  # a fleet question: only a ship name typed in capitals counts as naming a ship
            target = await tools.resolve_vessels(c, question, None, strict_caps=True)
            target["ambiguous"] = []
    return end, target


async def run_investigation(dsn: str, investigation_id: str, question: str | None, mmsi: list[int] | None,
                            window: str = "24h", end: datetime | None = None, origin: str = "analyst",
                            trigger: dict[str, Any] | None = None) -> dict[str, Any]:
    rt = Runtime(dsn, investigation_id)
    for name, h in AGENTS.items():
        rt.register(name, h)
    await rt.start()
    try:
        now, target = await _resolve(rt, question, mmsi)
        end = end or now
        vessels = [json.loads(json.dumps(v, default=str)) for v in target["vessels"]]
        near: list[str] = []
        if not vessels:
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
        out = await _orchestrate(rt, question, vessels, window, end, target.get("method"), near, origin, trigger)
        rt.set_progress(stage={"validated": "done", "unanswered": "declined"}.get(out["status"], out["status"]))
        return out
    except Exception as exc:
        rt.set_progress(stage="failed", error=f"{type(exc).__name__}: {exc}"[:300])
        return {"status": "failed", "error": f"{type(exc).__name__}: {exc}"[:500], "trace": rt.trace}
    finally:
        await rt.flush_progress()
        await rt.stop()


TRIGGER_PLAN = [("data_quality", "was the silence the ship's or AquaTrace's?"),
                ("route_intelligence", "where it was going and who it met"),
                ("analytics", "the warning that triggered the brief, in context")]


async def _plan(rt: Runtime, question: str | None, vessels: list[dict[str, Any]], window: str,
                origin: str) -> dict[str, Any]:
    if origin == "trigger":  # automatic briefs follow a fixed policy: no model decides what starts them
        raw = {"tasks": [{"id": f"T{i + 1}", "agent": a, "vessel": "V1", "purpose": why}
                         for i, (a, why) in enumerate(TRIGGER_PLAN)]}
        return {"plan": raw, "source": "trigger policy", "notes": [], "attempts": []}
    return await rt.request("planner", "plan_dag", {
        "question": question, "window": window, "fleet_only": not vessels,
        "vessels": [{"mmsi": v["mmsi"], "name": v["name"]} for v in vessels]})


async def _orchestrate(rt: Runtime, question: str | None, vessels: list[dict[str, Any]], window: str, end: datetime,
                       method: str | None, near: list[str], origin: str,
                       trigger: dict[str, Any] | None) -> dict[str, Any]:
    refs = {f"V{i + 1}": v for i, v in enumerate(vessels)}
    focus = focus_of(question)
    start = end - timedelta(seconds=SPANS[window])
    # 1. Plan: a DAG of specialist tasks, re-validated here before anything is signed.
    planned = await _plan(rt, question, vessels, window, origin)
    plan = planning.validate_plan(planned["plan"], list(refs))
    notes = list(planned.get("notes") or [])
    if (origin != "trigger" and vessels and plan.unsupported and not focus
            and not planning.wants_fleet(question)):
        # Everything the question asks about needs data AquaTrace does not have (owners, cargo, weather...):
        # decline instead of answering a different question about the same ship.
        names = _names(vessels)
        reason = (f"The question asks about {', '.join(plan.unsupported)}, which is not in AIS data, so it was not "
                  f"guessed at. AquaTrace can check {names}'s identity, movement, warnings, risk, route, port calls "
                  "and encounters instead.")
        scope = {"unsupported": reason, "reading": [f"Ship found: {names}."]}
        return {"status": "unanswered", "report": fleet.unanswered_report(question, scope), "trace": rt.trace,
                "mmsi": [v["mmsi"] for v in vessels], "error": reason}
    scopes: dict[str, dict[str, Any]] = {}  # fleet tasks: area, ship types, topics and window, read by rules
    unanswered: list[str] = []
    read: dict[str, dict[str, Any]] = {}  # each distinct question is read once, however many tasks repeat it

    async def read_scope(q: str | None, original: str | None) -> dict[str, Any]:
        key = json.dumps([q, original])
        if key not in read:
            read[key] = await rt.request("planner", "plan", {"question": q, "window": window, "original": original})
        return copy.deepcopy(read[key])

    seen: dict[str, str] = {}  # what a scope covers -> the task that already covers it
    for t in plan.tasks:
        if t.agent != "fleet":
            continue
        scope = await read_scope(t.question, question)
        if scope.get("unsupported") and question and t.question != question:
            # The planner's sub-question lost what made it answerable (often the area): read the scope from
            # the analyst's own words instead.
            retry = await read_scope(question, None)
            if not retry.get("unsupported"):
                notes.append(f"{t.id}: the sub-question \"{t.question}\" matched nothing checkable; its scope was "
                             "read from the original question.")
                scope = retry
        if scope.get("unsupported"):
            unanswered.append(scope["unsupported"])
            continue
        same = json.dumps({k: v for k, v in scope.items() if k != "reading"}, sort_keys=True, default=str)
        if same in seen:  # two sub-questions that read the same would only repeat the same counts
            notes.append(f"{t.id}: same area, ships and topics as {seen[same]}, so it was merged into it.")
            continue
        seen[same] = t.id
        if near:
            scope["reading"].append("No ship matched the question by name; if you meant one, put its name in quotes "
                                    "or give its MMSI. Close names: " + ", ".join(near) + ".")
        scopes[t.id] = scope
    kept = [t for t in plan.tasks if t.agent != "fleet" or t.id in scopes]
    if not kept:
        scope = {"unsupported": unanswered[0] if unanswered else "Nothing in the question could be planned.",
                 "reading": []}
        return {"status": "unanswered", "report": fleet.unanswered_report(question, scope), "trace": rt.trace,
                "mmsi": [], "error": scope["unsupported"]}
    ids = {t.id for t in kept}
    plan = planning.ExecutionPlan(tasks=[t.model_copy(update={"depends_on": [d for d in t.depends_on if d in ids]})
                                         for t in kept], unsupported=plan.unsupported)
    if unanswered:
        notes.append("Left out: " + " ".join(unanswered))

    def label(t: planning.PlanTask) -> str:
        if t.agent == "fleet":
            return fleet.scope_desc(scopes[t.id]) if t.id in scopes else (t.question or "")
        v = refs.get(t.vessel or "") or {}
        return str(v.get("name") or f"MMSI {v.get('mmsi')}")

    rt.set_progress(stage="gathering", plan={
        "source": planned.get("source"), "waves": [[t.id for t in w] for w in plan.waves()],
        "tasks": [{"id": t.id, "agent": t.agent, "label": label(t), "depends_on": t.depends_on,
                   "purpose": t.purpose} for t in plan.tasks]})
    for t in plan.tasks:
        rt.task_progress(t.id, status="pending")

    # 2. Gather: run the DAG wave by wave; the tasks in a wave run in parallel.
    payloads: dict[str, dict[str, Any]] = {}
    for t in plan.tasks:
        if t.agent == "fleet":
            s = scopes[t.id]
            payloads[t.id] = {"task": t.id, "question": t.question, "focus": [], "scope": s, "window": s["window"],
                              "start": (end - timedelta(seconds=SPANS[s["window"]])).isoformat(),
                              "end": end.isoformat()}
        else:
            payloads[t.id] = {"task": t.id, "question": question, "focus": focus, "vessel": refs[t.vessel or ""],
                              "window": window, "start": start.isoformat(), "end": end.isoformat()}
    outputs: dict[str, dict[str, Any]] = {}
    errors: dict[str, str] = {}
    agent_of = {t.id: t.agent for t in plan.tasks}

    def upstream(t: planning.PlanTask) -> list[str]:
        out = []
        for d in t.depends_on:
            o = outputs.get(d)
            if o:
                seen = [s["observation"] for s in o["steps"] if s.get("observation")]
                out.append(f"{d} ({agent_of[d]}): {json.dumps(seen[:3], default=str)[:600]}")
        return out

    async def run(t: planning.PlanTask) -> tuple[str, dict[str, Any] | Exception]:
        rt.task_progress(t.id, status="running", started=datetime.now(UTC).isoformat())
        try:
            out = await rt.request(t.agent, "assess", {**payloads[t.id], "notes": upstream(t)})
            rt.task_progress(t.id, status="done", tool_calls=out.get("tool_calls"), ms=out.get("ms"),
                             evidence=len(out.get("evidence") or []), reasoner=out.get("reasoner"),
                             stop_reason=out.get("stop_reason"))
            return t.id, out
        except Exception as exc:  # one failed task does not sink the others
            rt.task_progress(t.id, status="failed", error=f"{type(exc).__name__}: {exc}"[:200])
            return t.id, exc

    for wave in plan.waves():
        for tid, out in await asyncio.gather(*(run(t) for t in wave)):
            if isinstance(out, Exception):
                errors[tid] = f"{type(out).__name__}: {out}"[:300]
            else:
                outputs[tid] = out
    if not outputs:
        raise RuntimeError("every planned task failed: " + "; ".join(f"{k}: {v}" for k, v in errors.items()))
    facts = [o["facts"] for o in outputs.values()]
    fleet_tasks = [t for t in plan.tasks if t.agent == "fleet" and t.id in outputs]
    ship_tasks = [t for t in plan.tasks if t.agent != "fleet" and t.id in outputs]
    mode = "mixed" if fleet_tasks and ship_tasks else ("fleet" if fleet_tasks else "vessel")

    # 3. Draft, explain, validate.
    rt.set_progress(stage="drafting")
    draft = await rt.request("investigation", "draft", {
        "question": question, "mode": mode,
        "tasks": [{"task": tid, "agent": agent_of[tid], "evidence": o["evidence"]} for tid, o in outputs.items()]})
    claim_tasks: dict[str, str] = draft["claim_tasks"]
    answer_ids: list[str] = draft["answer_claim_ids"]
    rt.set_progress(stage="explaining", claims=len(draft["claims"]))
    claims = (await rt.request("explainability", "explain", {"claims": draft["claims"], "facts": facts}))["claims"]
    rt.set_progress(stage="validating")
    results = {r["claim"]: r for r in (await rt.request("validator", "validate", {"claims": claims}))["results"]}
    rt.set_progress(failed=len([r for r in results.values() if r["status"] != "verified"]))

    # 4. Self-correct: failed claims go back to the investigation agent, at most MAX_RETRIES rounds.
    repairs: list[dict[str, Any]] = []
    for attempt in range(1, MAX_RETRIES + 1):
        failures = [r for r in results.values() if r["status"] != "verified"]
        if not failures:
            break
        rt.set_progress(stage="correcting", round=attempt, failed=len(failures))
        decisions = (await rt.request("investigation", "validation_failed", {
            "failures": failures, "claims": claims, "answer_claim_ids": answer_ids, "attempt": attempt,
            "max_retries": MAX_RETRIES}))["decisions"]
        groups: dict[str, list[dict[str, Any]]] = {}
        for d in decisions:
            if d["action"] == "requery":
                key = json.dumps([claim_tasks.get(d["claim"]), d["tool"], d["args"]], sort_keys=True, default=str)
                groups.setdefault(key, []).append(d)
        replacements: dict[str, list[dict[str, Any]]] = {}
        for ds in groups.values():
            tid = claim_tasks.get(ds[0]["claim"], "")
            if tid not in payloads:
                continue
            try:
                out = await rt.request(agent_of[tid], "requery", {**payloads[tid], "tool": ds[0]["tool"],
                                                                  "args": ds[0]["args"]})
            except Exception as exc:
                for d in ds:
                    d["requery_error"] = f"{type(exc).__name__}: {exc}"[:200]
                continue
            facts.append(out["facts"])
            for d in ds:
                replacements[d["claim"]] = out["evidence"]
        drop = [d["claim"] for d in decisions if d["action"] == "drop"]
        revised = await rt.request("investigation", "revise", {"claims": claims, "drop": drop,
                                                              "replacements": replacements})
        claims = revised["claims"]
        for cid in drop:
            results.pop(cid, None)
        changed = revised["changed"]
        if changed:
            redo = (await rt.request("explainability", "explain", {
                "claims": [c for c in claims if c["id"] in changed], "facts": facts}))["claims"]
            redone = {c["id"]: c for c in redo}
            claims = [redone.get(c["id"], c) for c in claims]
            for r in (await rt.request("validator", "validate", {"claims": redo}))["results"]:
                results[r["claim"]] = r
        answer_ids = [i for i in answer_ids if i not in drop]
        repairs.append({"round": attempt, "decisions": decisions, "changed": changed,
                        "unresolved": revised["unresolved"],
                        "after": {cid: results[cid]["status"] for cid in changed if cid in results}})
    validation = summarize(results, repairs)
    rt.set_progress(stage="reporting", counts=validation.get("counts"), failed=0)

    # 5. Report.
    names = _names(vessels)
    fleet_scopes: list[dict[str, Any]] = [{"task": t.id, "scope": scopes[t.id]} for t in fleet_tasks]
    desc = " and ".join(dict.fromkeys(fleet.scope_desc(fs["scope"]) for fs in fleet_scopes))  # same scope once
    title = {"vessel": f"Investigation: {names}", "fleet": f"Fleet question: {desc[:1].upper()}{desc[1:]}",
             "mixed": f"Investigation: {names}, and {desc}"}[mode]
    if origin == "trigger":
        title = f"Automatic brief: {names}"
    runs = [{"task": tid, "agent": agent_of[tid], "vessel": (payloads[tid].get("vessel") or {}).get("mmsi"),
             "vessel_name": (payloads[tid].get("vessel") or {}).get("name"),
             "question": payloads[tid]["question"] if agent_of[tid] == "fleet" else None,
             "reasoner": o.get("reasoner"), "reasoner_note": o.get("reasoner_note"), "stop_reason": o.get("stop_reason"),
             "steps": o.get("steps"), "tool_calls": o.get("tool_calls"), "ms": o.get("ms"),
             "evidence": len(o.get("evidence") or []), "rejected": o.get("rejected") or []}
            for tid, o in outputs.items()]
    plan_view = {"source": planned.get("source"), "notes": notes, "attempts": planned.get("attempts") or [],
                 "unsupported": plan.unsupported, "errors": errors,
                 "tasks": [{**t.model_dump(), "vessel_mmsi": (refs.get(t.vessel or "") or {}).get("mmsi"),
                            "vessel_name": (refs.get(t.vessel or "") or {}).get("name"),
                            "status": "failed" if t.id in errors else "done"} for t in plan.tasks],
                 "waves": [[t.id for t in w] for w in plan.waves()]}
    first_scope = fleet_scopes[0]["scope"] if fleet_scopes else None
    wname = first_scope["window"] if mode == "fleet" and first_scope else window
    report = await rt.request("reporting", "render", {
        "title": title, "question": question,
        "window": {"name": wname, "start": (end - timedelta(seconds=SPANS[wname])).isoformat(), "end": end.isoformat()},
        "claims": claims, "validation": validation, "focus": focus, "answer_claim_ids": answer_ids,
        "narrative": draft["narrative"], "narrative_source": draft["narrative_source"], "mode": mode,
        "scope": first_scope, "fleet_scopes": fleet_scopes, "claim_tasks": claim_tasks, "plan": plan_view,
        "agent_runs": runs, "repairs": repairs, "rejected_evidence": draft["rejected"], "origin": origin,
        "trigger": trigger})
    reading = " ".join(r for fs in fleet_scopes for r in fs["scope"]["reading"])
    parts = [x for x in (method, ("fleet question: " + reading) if reading else None) if x]
    report["resolution"] = {"method": "; ".join(parts) or "planned", "vessels": [v["mmsi"] for v in vessels]}
    return {"status": validation["status"], "report": report, "validation": validation, "trace": rt.trace,
            "mmsi": [v["mmsi"] for v in vessels]}
