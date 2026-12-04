"""Live view of the agents: who exists, who is working right now, what they said, how they perform.

Everything here is read from records the agents already leave behind, so the page shows what really
happened rather than a simulation:

* every signed agent message is written to ``audit_log`` as it is sent (``investigation.agents``);
* each finished investigation stores its trace with per-agent durations and tool calls;
* the data agents record their runs in ``analytics_runs``, ``ingestion_status`` and ``window_metric``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query
from investigation.catalog import DATA_AGENTS, TRIGGERS_BY_DATA_AGENT, investigation_agents, links
from pydantic import BaseModel, Field

from services.api.v1.auth import Viewer
from services.api.v1.common import Envelope, make_meta
from services.api.v1.db import fetch_all, get_conn
from services.api.v1.queries import DBConn

router = APIRouter(prefix="/api/v1/agents", tags=["agents"])
Conn = Annotated[DBConn, Depends(get_conn)]


class AgentStats(BaseModel):
    messages_24h: int
    runs_24h: int
    avg_ms: float | None
    p95_ms: float | None
    errors_24h: int
    tool_calls_avg: float | None


class ToolSpec(BaseModel):
    name: str
    doc: str
    signature: str
    cost: int
    core: bool


class Agent(BaseModel):
    id: str
    name: str
    stage: int
    lane: str
    role: str
    tools: list[str]
    quota: int | None
    timeout_s: int | None
    tool_specs: list[ToolSpec] = []
    state: str  # working | idle
    last_active: str | None
    stats: AgentStats


class AgentLink(BaseModel):
    source: str
    target: str
    kind: str


class AgentEvent(BaseModel):
    id: int
    ts: str
    sender: str
    recipient: str
    kind: str
    status: str
    investigation: str | None
    payload_sha256: str | None


class RunStep(BaseModel):
    agent: str
    kind: str
    ts: str
    done: bool


class ProgressStep(BaseModel):
    n: int
    by: str
    action: str
    args: dict[str, Any] | None = None
    thought: str | None = None
    state: str = "done"  # running | done
    evidence: int | None = None
    ms: int | None = None


class ProgressTask(BaseModel):
    id: str
    agent: str
    label: str
    depends_on: list[str] = []
    purpose: str | None = None
    status: str = "pending"  # pending | running | done | failed
    steps: int = 0
    step: ProgressStep | None = Field(None, description="the tool step running now, or the last one")
    tool_calls: int | None = None
    evidence: int | None = None
    ms: int | None = None
    reasoner: str | None = None
    stop_reason: str | None = None
    error: str | None = None


class RunProgress(BaseModel):
    stage: str = Field(description="planning | gathering | drafting | explaining | validating | correcting | "
                                   "reporting | done | declined | blocked | failed")
    source: str | None = Field(None, description="who wrote the plan: llm | rules | trigger policy")
    waves: list[list[str]] = []
    tasks: list[ProgressTask] = []
    round: int | None = None
    claims: int | None = None
    failed: int | None = None
    counts: dict[str, int] | None = None
    updated: str | None = None


TERMINAL = {"validated": "done", "unanswered": "declined", "blocked": "blocked", "failed": "failed"}


def _progress(inv: dict[str, Any], report: dict[str, Any]) -> RunProgress | None:
    """The run's task DAG with live state: written by the orchestrator while it runs, rebuilt from the
    stored plan for runs from before live progress existed."""
    live = inv.get("progress") or {}
    stage = TERMINAL.get(inv["status"], live.get("stage") or "planning")
    if live.get("plan"):
        state = live.get("tasks") or {}
        tasks = [ProgressTask(**{**t, **{k: v for k, v in (state.get(t["id"]) or {}).items() if k != "started"}})
                 for t in live["plan"]["tasks"]]
        return RunProgress(stage=stage, source=live["plan"].get("source"), waves=live["plan"].get("waves") or [],
                           tasks=tasks, round=live.get("round"), claims=live.get("claims"), failed=live.get("failed"),
                           counts=live.get("counts"), updated=live.get("updated"))
    plan = report.get("plan") or {}
    if not plan.get("tasks"):
        return RunProgress(stage=stage, updated=live.get("updated")) if live else None
    runs = {r["task"]: r for r in report.get("agent_runs") or []}
    tasks = []
    for t in plan["tasks"]:
        r = runs.get(t["id"]) or {}
        last = (r.get("steps") or [None])[-1]
        tasks.append(ProgressTask(
            id=t["id"], agent=t["agent"], label=t.get("vessel_name") or t.get("question") or t["id"],
            depends_on=t.get("depends_on") or [], purpose=t.get("purpose"), status=t.get("status", "done"),
            steps=len(r.get("steps") or []), tool_calls=r.get("tool_calls"), evidence=r.get("evidence"),
            ms=r.get("ms"), reasoner=r.get("reasoner"), stop_reason=r.get("stop_reason"),
            step=ProgressStep(**{k: v for k, v in last.items() if k in ProgressStep.model_fields}) if last else None))
    return RunProgress(stage=stage, source=plan.get("source"), waves=plan.get("waves") or [], tasks=tasks,
                       round=len(report.get("repairs") or []) or None, claims=len(report.get("claims") or []),
                       counts=(inv.get("validation") or {}).get("counts"))


class AgentRun(BaseModel):
    id: str
    question: str | None
    status: str
    origin: str = "analyst"
    plan_source: str | None = None
    repairs: int = 0
    created_by: str
    created_at: str
    completed_at: str | None
    duration_s: float | None
    mode: str | None
    working: list[str]
    claims: int | None
    verified: int | None
    steps: list[RunStep]
    progress: RunProgress | None = None


class DataAgent(BaseModel):
    id: str
    name: str
    kind: str
    role: str
    state: str  # ok | late | error | unknown
    last_active: str | None
    detail: str | None
    durations_s: list[float]
    triggers: list[str] = []  # finding types this agent turns into automatic investigations


class AgentTrigger(BaseModel):
    id: int
    created_at: str
    sender: str
    sender_name: str
    mmsi: int
    vessel_name: str | None
    anomaly_id: int | None
    anomaly_type: str | None
    severity: str | None
    reason: str | None
    status: str
    status_detail: str | None
    investigation_id: str | None
    investigation_status: str | None


class AgentTotals(BaseModel):
    messages_1h: int
    messages_24h: int
    rejected_24h: int
    investigations_24h: int
    by_status_24h: dict[str, int]
    avg_pipeline_s: float | None
    running: int
    triggers_24h: int = 0
    auto_briefs_24h: int = 0


class AgentActivity(BaseModel):
    now: str
    agents: list[Agent]
    links: list[AgentLink]
    runs: list[AgentRun]
    events: list[AgentEvent]
    data_agents: list[DataAgent]
    triggers: list[AgentTrigger] = []
    totals: AgentTotals


def _iso(t: datetime | None) -> str | None:
    return t.isoformat() if t else None


async def _events(conn: DBConn, limit: int) -> list[AgentEvent]:
    rows = await fetch_all(conn, """
        SELECT id, ts, actor, action, entity_id, details FROM audit_log
        WHERE actor LIKE 'agent:%%' ORDER BY id DESC LIMIT %s""", (limit,))
    return [AgentEvent(id=r["id"], ts=r["ts"].isoformat(), sender=r["actor"].removeprefix("agent:"),
                       recipient=(r["details"] or {}).get("to", "?"), kind=r["action"].removeprefix("agent."),
                       status=(r["details"] or {}).get("status", "sent"), investigation=r["entity_id"],
                       payload_sha256=(r["details"] or {}).get("payload_sha256")) for r in rows]


async def _runs(conn: DBConn) -> list[AgentRun]:
    invs = await fetch_all(conn, """
        (SELECT * FROM investigations WHERE status = 'running' AND created_at > now() - interval '10 minutes')
        UNION ALL
        (SELECT * FROM investigations WHERE status <> 'running' ORDER BY created_at DESC LIMIT 8)
        ORDER BY created_at DESC""")
    if not invs:
        return []
    msgs = await fetch_all(conn, """
        SELECT entity_id, ts, actor, action, details FROM audit_log
        WHERE actor LIKE 'agent:%%' AND entity_id = ANY(%s) ORDER BY id""", ([str(i["id"]) for i in invs],))
    by_inv: dict[str, list[dict[str, Any]]] = {}
    for m in msgs:
        by_inv.setdefault(m["entity_id"], []).append(m)
    out = []
    for inv in invs:
        steps: list[RunStep] = []
        pending: dict[str, int] = {}  # agent -> index of its open step
        for m in by_inv.get(str(inv["id"]), []):
            sender = m["actor"].removeprefix("agent:")
            to = (m["details"] or {}).get("to", "")
            if sender == "orchestrator":  # a request: the recipient starts working
                pending[to] = len(steps)
                steps.append(RunStep(agent=to, kind=m["action"].removeprefix("agent."), ts=m["ts"].isoformat(),
                                     done=False))
            elif sender in pending:  # its reply: that step is done
                steps[pending.pop(sender)].done = True
        running = inv["status"] == "running"
        report = inv["report"] or {}
        counts = (inv["validation"] or {}).get("counts") or {}
        dur = (inv["completed_at"] - inv["created_at"]).total_seconds() if inv["completed_at"] else None
        out.append(AgentRun(
            id=str(inv["id"]), question=inv["question"], status=inv["status"], created_by=inv["created_by"],
            origin=inv.get("origin") or "analyst", plan_source=(report.get("plan") or {}).get("source"),
            repairs=len(report.get("repairs") or []),
            created_at=inv["created_at"].isoformat(), completed_at=_iso(inv["completed_at"]),
            duration_s=round(dur, 1) if dur is not None else None,
            mode=report.get("mode") or ("unanswered" if inv["status"] == "unanswered" else None),
            working=(["orchestrator", *pending] if running else []),
            claims=len(report.get("claims") or []) or None, verified=counts.get("verified"), steps=steps,
            progress=_progress(inv, report)))
    return out


async def _agent_stats(conn: DBConn) -> dict[str, dict[str, Any]]:
    trace = await fetch_all(conn, """
        SELECT t->>'agent' AS agent, count(*) AS runs,
               avg((t->>'duration_ms')::float) AS avg_ms,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY (t->>'duration_ms')::float) AS p95_ms,
               count(*) FILTER (WHERE t->>'error' IS NOT NULL) AS errors,
               avg((t->>'tool_calls')::float) AS tool_calls
        FROM investigations i, jsonb_array_elements(i.trace) t
        WHERE i.created_at > now() - interval '24 hours' AND t ? 'agent' AND t ? 'duration_ms'
        GROUP BY 1""")
    sent = await fetch_all(conn, """
        SELECT replace(actor, 'agent:', '') AS agent, count(*) AS n, max(ts) AS last
        FROM audit_log WHERE actor LIKE 'agent:%%' AND ts > now() - interval '24 hours' GROUP BY 1""")
    last = await fetch_all(conn, """
        SELECT replace(actor, 'agent:', '') AS agent, max(ts) AS last FROM audit_log
        WHERE actor LIKE 'agent:%%' AND id > (SELECT coalesce(max(id), 0) - 20000 FROM audit_log) GROUP BY 1""")
    stats: dict[str, dict[str, Any]] = {}
    for r in trace:
        stats.setdefault(r["agent"], {}).update(runs=r["runs"], avg_ms=r["avg_ms"], p95_ms=r["p95_ms"],
                                                errors=r["errors"], tool_calls=r["tool_calls"])
    for r in sent:
        stats.setdefault(r["agent"], {})["messages"] = r["n"]
    for r in last:
        stats.setdefault(r["agent"], {})["last"] = r["last"]
    return stats


async def _data_agents(conn: DBConn, now: datetime) -> list[DataAgent]:
    runs = await fetch_all(conn, """
        SELECT job, started_at, finished_at, error, vessels FROM (
            SELECT *, row_number() OVER (PARTITION BY job ORDER BY started_at DESC) AS k FROM analytics_runs
            WHERE started_at > now() - interval '2 days') r
        WHERE k <= 12 ORDER BY job, started_at""")
    by_job: dict[str, list[dict[str, Any]]] = {}
    for r in runs:
        by_job.setdefault(r["job"], []).append(r)
    ingest = {r["instance"]: r for r in await fetch_all(conn, "SELECT instance, updated_at, snapshot FROM ingestion_status")}
    spark = await fetch_all(conn, "SELECT max(window_end) AS last FROM window_metric")
    out = []
    for a in DATA_AGENTS:
        last: datetime | None = None
        detail: str | None = None
        error = False
        durations: list[float] = []
        if a["kind"] == "ingestion":
            name = "aisstream-1-producer" if a["id"] == "producer" else "aisstream-1"
            row = ingest.get(name)
            if row:
                last = row["updated_at"]
                snap = row["snapshot"] or {}
                rate = sum((snap.get("messages_per_sec_60s") or {}).values())
                detail = f"{rate:.0f} messages/s, " + ("connected" if snap.get("connected") else "disconnected")
                error = not snap.get("connected", True)
        elif a["kind"] == "spark":
            last = spark[0]["last"] if spark else None
            detail = "latest 5-minute window closed" if last else "no windows yet"
        else:
            jobs = by_job.get(a["id"], [])
            if jobs:
                latest = jobs[-1]
                last = latest["finished_at"] or latest["started_at"]
                durations = [round((j["finished_at"] - j["started_at"]).total_seconds(), 1)
                             for j in jobs if j["finished_at"]]
                error = bool(latest["error"])
                detail = (f"error: {str(latest['error'])[:120]}" if error else
                          f"last run {durations[-1]:.0f} s" + (f", {latest['vessels']} ships" if latest["vessels"]
                                                              else "") if durations else "running")
        if last is None:
            state = "unknown"
        elif error:
            state = "error"
        else:
            state = "ok" if (now - last).total_seconds() <= a["every_s"] * 3 + 60 else "late"
        out.append(DataAgent(id=a["id"], name=a["name"], kind=a["kind"], role=a["role"], state=state,
                             last_active=_iso(last), detail=detail, durations_s=durations,
                             triggers=TRIGGERS_BY_DATA_AGENT.get(a["id"], [])))
    return out


async def _triggers(conn: DBConn, limit: int = 20) -> list[AgentTrigger]:
    from investigation.triggers import SENDER_NAME

    try:
        rows = await fetch_all(conn, """
            SELECT t.*, v.name AS vessel_name, i.status AS inv_status FROM agent_triggers t
            LEFT JOIN vessels v ON v.mmsi = t.mmsi LEFT JOIN investigations i ON i.id = t.investigation_id
            ORDER BY t.id DESC LIMIT %s""", (limit,))
    except Exception:  # table not migrated yet
        return []
    return [AgentTrigger(id=r["id"], created_at=r["created_at"].isoformat(), sender=r["sender"],
                         sender_name=SENDER_NAME.get(r["sender"], r["sender"]), mmsi=r["mmsi"],
                         vessel_name=r["vessel_name"], anomaly_id=r["anomaly_id"], anomaly_type=r["anomaly_type"],
                         severity=r["severity"], reason=r["reason"], status=r["status"],
                         status_detail=r["status_detail"],
                         investigation_id=str(r["investigation_id"]) if r["investigation_id"] else None,
                         investigation_status=r["inv_status"]) for r in rows]


@router.get("/activity", response_model=Envelope[AgentActivity],
            summary="Live agent activity: agents, message stream, investigations in flight, data agents")
async def activity(_: Viewer, conn: Conn, limit: Annotated[int, Query(ge=10, le=200)] = 60
                   ) -> Envelope[AgentActivity]:
    now = datetime.now(UTC)
    events = await _events(conn, limit)
    runs = await _runs(conn)
    stats = await _agent_stats(conn)
    inv = await fetch_all(conn, """
        SELECT status, count(*) AS n, avg(extract(epoch FROM completed_at - created_at)) AS avg_s
        FROM investigations WHERE created_at > now() - interval '24 hours' GROUP BY 1""")
    working = {a for r in runs for a in r.working}
    # The orchestrator's own work is the whole investigation: use those timings for it.
    n_inv = sum(r["n"] for r in inv)
    timed = [r for r in inv if r["avg_s"] is not None]
    stats.setdefault("orchestrator", {}).update(
        runs=n_inv, avg_ms=(sum(r["avg_s"] * r["n"] for r in timed) / sum(r["n"] for r in timed) * 1000) if timed
        else None, errors=sum(r["n"] for r in inv if r["status"] == "failed"))
    agents = []
    for a in investigation_agents():
        s = stats.get(a["id"], {})
        agents.append(Agent(
            **{k: a[k] for k in ("id", "name", "stage", "lane", "role", "tools", "quota", "timeout_s", "tool_specs")},
            state="working" if a["id"] in working else "idle", last_active=_iso(s.get("last")),
            stats=AgentStats(messages_24h=int(s.get("messages") or 0), runs_24h=int(s.get("runs") or 0),
                             avg_ms=round(s["avg_ms"], 1) if s.get("avg_ms") is not None else None,
                             p95_ms=round(s["p95_ms"], 1) if s.get("p95_ms") is not None else None,
                             errors_24h=int(s.get("errors") or 0),
                             tool_calls_avg=round(s["tool_calls"], 1) if s.get("tool_calls") is not None else None)))
    tot = (await fetch_all(conn, """
        SELECT (SELECT count(*) FROM audit_log WHERE actor LIKE 'agent:%%' AND ts > now() - interval '1 hour') AS m1,
               (SELECT count(*) FROM audit_log WHERE actor LIKE 'agent:%%' AND ts > now() - interval '24 hours') AS m24,
               (SELECT count(*) FROM audit_log WHERE actor LIKE 'agent:%%' AND ts > now() - interval '24 hours'
                  AND details->>'status' LIKE 'rejected%%') AS rej""", ()))[0]
    done = [r for r in inv if r["status"] in ("validated", "blocked", "unanswered") and r["avg_s"] is not None]
    weight = sum(r["n"] for r in done)
    totals = AgentTotals(
        messages_1h=tot["m1"], messages_24h=tot["m24"], rejected_24h=tot["rej"],
        investigations_24h=sum(r["n"] for r in inv), by_status_24h={r["status"]: r["n"] for r in inv},
        avg_pipeline_s=round(sum(r["avg_s"] * r["n"] for r in done) / weight, 1) if weight else None,
        running=sum(1 for r in runs if r.status == "running"))
    triggers = await _triggers(conn)
    day_ago = now.timestamp() - 86400
    totals.triggers_24h = sum(1 for t in triggers if datetime.fromisoformat(t.created_at).timestamp() > day_ago)
    totals.auto_briefs_24h = sum(1 for t in triggers if t.investigation_id and t.status == "done"
                                 and datetime.fromisoformat(t.created_at).timestamp() > day_ago)
    data = AgentActivity(now=now.isoformat(), agents=agents,
                         links=[AgentLink(source=x["from"], target=x["to"], kind=x["kind"]) for x in links()],
                         runs=runs, events=events, data_agents=await _data_agents(conn, now), triggers=triggers,
                         totals=totals)
    return Envelope[AgentActivity](data=data, meta=make_meta("derived", method="audit_log + investigation traces"))
