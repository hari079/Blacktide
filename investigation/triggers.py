"""Event-driven investigations: data agents ask the Orchestrator for an automatic brief.

When a data agent records a serious finding (Dark-ship watch: a ship silent for hours; Vessel
analytics: an impossible position jump; Fleet metrics: two ships claiming one IMO number; Meetings at
sea: a rendezvous away from port), it signs a ``trigger`` envelope with its own key and writes it to
the ``agent_triggers`` outbox (the data agents run in another process than the API).

The API's ``TriggerService`` publishes each pending envelope onto the in-process event bus, where the
Orchestrator's trigger inbox verifies it like any agent message (signature, allow-list, freshness,
replay), applies the policy (rate limit, one brief per ship per period) and runs an investigation
with a fixed plan (Data quality + Route intelligence + Analytics -> Investigation -> Validator ->
Reporting), then the Answer agent. The verified brief appears in the UI before anyone asks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict
from typing import Any

import psycopg
from psycopg.rows import dict_row

from investigation.security import Envelope, SecurityError, Verifier, agent_key, master_secret, sign

logger = logging.getLogger("investigation.triggers")

# finding type -> (sender data agent, severities that trigger, the question the brief answers)
RULES: dict[str, tuple[str, set[str], str]] = {
    "ais_gap": ("data.dark", {"high", "critical"},
                "Why did {name} (MMSI {mmsi}) go silent, and was it the ship or the receivers?"),
    "position_jump": ("data.vessels", {"high", "critical"},
                      "Did {name} (MMSI {mmsi}) spoof its position?"),
    "imo_conflict": ("data.fleet", {"high", "critical"},
                     "Is the identity {name} (MMSI {mmsi}) broadcasts consistent?"),
    "rendezvous": ("data.rendezvous", {"medium", "high", "critical"},
                   "Did {name} (MMSI {mmsi}) meet another ship at sea?"),
}
SENDER_NAME = {"data.dark": "Dark-ship watch", "data.vessels": "Vessel analytics", "data.fleet": "Fleet metrics",
               "data.rendezvous": "Meetings at sea"}
MAX_PER_HOUR = 6          # automatic investigations started per hour, across all triggers
PER_VESSEL_HOURS = 12     # at most one automatic brief per ship in this period
MAX_AGE_S = 900           # a trigger older than this is stale: the situation may have moved on
POLL_S = 10.0


def qualifies(anomaly_type: str, severity: str) -> str | None:
    """The sender data agent if this finding should start an automatic investigation."""
    rule = RULES.get(anomaly_type)
    return rule[0] if rule and severity in rule[1] else None


def make_envelope(sender: str, payload: dict[str, Any], master: bytes | None = None) -> Envelope:
    master = master or master_secret()
    return sign(Envelope(sender, "orchestrator", "trigger", f"trigger:{payload.get('anomaly_id')}", payload),
                agent_key(master, sender))


async def publish(conn: psycopg.AsyncConnection[Any], anomaly_id: int, mmsi: int, anomaly_type: str, severity: str,
                  summary: str | None) -> bool:
    """Called by a data agent right after it records a finding. True when a trigger was written."""
    sender = qualifies(anomaly_type, severity)
    if not sender:
        return False
    try:
        env = make_envelope(sender, {"anomaly_id": anomaly_id, "mmsi": mmsi, "anomaly_type": anomaly_type,
                                     "severity": severity, "summary": (summary or "")[:300]})
    except SecurityError:  # this process has no signing secret: data agents then stay passive
        return False
    cur = await conn.execute("""
        INSERT INTO agent_triggers (sender, kind, mmsi, anomaly_id, anomaly_type, severity, reason, envelope)
        VALUES (%s, 'trigger', %s, %s, %s, %s, %s, %s) ON CONFLICT (anomaly_id) WHERE anomaly_id IS NOT NULL
        DO NOTHING RETURNING id""",
        (sender, mmsi, anomaly_id, anomaly_type, severity, (summary or "")[:300], json.dumps(asdict(env))))
    return (await cur.fetchone()) is not None


def envelope_of(row: dict[str, Any]) -> Envelope:
    e = row["envelope"]
    return Envelope(**{k: e[k] for k in ("sender", "recipient", "kind", "investigation_id", "payload", "reply_to",
                                         "id", "ts", "nonce", "sig")})


class TriggerService:
    """Moves pending triggers from the outbox onto the event bus, and runs the Orchestrator's trigger inbox."""

    def __init__(self, dsn: str, bus: Any | None = None) -> None:
        from services.realtime.bus import InProcessEventBus

        self.dsn = dsn
        self.bus = bus or InProcessEventBus()
        self.verifier = Verifier(master_secret(), max_skew_s=MAX_AGE_S)
        self._busy: set[asyncio.Task[None]] = set()

    async def conn(self) -> psycopg.AsyncConnection[dict[str, Any]]:
        return await psycopg.AsyncConnection.connect(self.dsn, autocommit=True, row_factory=dict_row)

    async def claim(self, limit: int = 3) -> list[dict[str, Any]]:
        async with await self.conn() as c:
            cur = await c.execute("""
                UPDATE agent_triggers SET status = 'running', processed_at = now()
                WHERE id IN (SELECT id FROM agent_triggers WHERE status = 'pending' ORDER BY id
                             FOR UPDATE SKIP LOCKED LIMIT %s) RETURNING *""", (limit,))
            return sorted(await cur.fetchall(), key=lambda r: r["id"])  # UPDATE .. RETURNING has no order

    async def finish(self, trigger_id: int, status: str, detail: str | None, inv: str | None = None) -> None:
        async with await self.conn() as c:
            await c.execute("UPDATE agent_triggers SET status = %s, status_detail = %s, investigation_id = %s, "
                            "processed_at = now() WHERE id = %s", (status, (detail or "")[:500], inv, trigger_id))

    async def _audit(self, c: psycopg.AsyncConnection[Any], env: Envelope, status: str, inv: str | None) -> None:
        await c.execute("INSERT INTO audit_log (actor, action, entity, entity_id, details) VALUES (%s, %s, %s, %s, %s)",
                        (f"agent:{env.sender}", "agent.trigger", "investigation", inv or env.investigation_id,
                         json.dumps({"to": "orchestrator", "msg": env.id, "payload_sha256": env.payload_sha256(),
                                     "status": status})))

    async def handle(self, row: dict[str, Any]) -> dict[str, Any]:
        """The Orchestrator's trigger inbox: verify, apply the policy, investigate, answer."""
        from investigation.agents import run_answer, run_investigation

        env = envelope_of(row)
        try:
            self.verifier.verify(env, "orchestrator")
        except SecurityError as exc:
            async with await self.conn() as c:
                await self._audit(c, env, f"rejected: {exc}", None)
            await self.finish(row["id"], "rejected", str(exc))
            return {"status": "rejected", "reason": str(exc)}
        p = env.payload
        async with await self.conn() as c:
            recent = await (await c.execute(
                "SELECT count(*) AS n FROM investigations WHERE origin = 'trigger' AND created_at > now() - "
                "interval '1 hour'")).fetchone()
            same = await (await c.execute(
                "SELECT id FROM investigations WHERE origin = 'trigger' AND %s = ANY(mmsi) AND created_at > now() - "
                "make_interval(hours => %s) LIMIT 1", (p["mmsi"], PER_VESSEL_HOURS))).fetchone()
            reason = None
            if same:
                reason = f"already briefed on this ship in the last {PER_VESSEL_HOURS} h"
            elif (recent or {}).get("n", 0) >= MAX_PER_HOUR:
                reason = f"rate limit: {MAX_PER_HOUR} automatic investigations per hour"
            if reason:
                await self._audit(c, env, f"skipped: {reason}", str(same["id"]) if same else None)
                await self.finish(row["id"], "skipped", reason, str(same["id"]) if same else None)
                return {"status": "skipped", "reason": reason}
            v = await (await c.execute("SELECT name FROM vessels WHERE mmsi = %s", (p["mmsi"],))).fetchone()
            name = (v or {}).get("name") or "the vessel"
            question = RULES[p["anomaly_type"]][2].format(name=name, mmsi=p["mmsi"])
            inv_id = str(uuid.uuid4())
            await c.execute("""INSERT INTO investigations (id, created_by, question, mmsi, window_name, status, origin,
                                                           trigger_id)
                               VALUES (%s, %s, %s, %s, '24h', 'running', 'trigger', %s)""",
                            (inv_id, f"agent:{env.sender}", question, [p["mmsi"]], row["id"]))
            await self._audit(c, env, "accepted", inv_id)
        await self.finish(row["id"], "running", "investigating", inv_id)
        trigger = {"id": row["id"], "sender": env.sender, "sender_name": SENDER_NAME.get(env.sender, env.sender),
                   "anomaly_id": p["anomaly_id"], "anomaly_type": p["anomaly_type"], "severity": p["severity"],
                   "summary": p.get("summary"), "message": env.id}
        t0 = time.perf_counter()
        result = await run_investigation(self.dsn, inv_id, question, [p["mmsi"]], "24h", origin="trigger",
                                         trigger=trigger)
        report = result.get("report")
        if result["status"] == "validated" and report:
            try:  # the brief arrives with its direct answer already written and checked
                ans = await run_answer(self.dsn, inv_id, question, report)
                ans.pop("trace", None)
                report["ai_answer"] = {k: ans.get(k) for k in ("status", "text", "cited", "reason", "model", "question",
                                                                "ms", "attempts", "fallback")}
            except Exception as exc:  # the verified brief stands without it
                logger.warning("answer for automatic brief %s failed: %s", inv_id, exc)
        async with await self.conn() as c:
            await c.execute("""
                UPDATE investigations SET status = %s, report = %s, validation = %s, trace = %s, error = %s,
                       completed_at = now() WHERE id = %s""",
                (result["status"], json.dumps(report, default=str), json.dumps(result.get("validation"), default=str),
                 json.dumps(result.get("trace", []), default=str), result.get("error"), inv_id))
        await self.finish(row["id"], "done" if result["status"] != "failed" else "failed",
                          f"{result['status']} in {time.perf_counter() - t0:.1f} s", inv_id)
        return {"status": result["status"], "investigation": inv_id}

    async def process_pending(self, limit: int = 3) -> list[dict[str, Any]]:
        """One pass without the bus (tests, cron)."""
        return [await self.handle(r) for r in await self.claim(limit)]

    async def run(self, stop: asyncio.Event) -> None:
        sub = self.bus.subscribe("agent.orchestrator.trigger", maxsize=50)
        inbox = asyncio.create_task(self._inbox(sub, stop))
        try:
            while not stop.is_set():
                try:
                    for row in await self.claim():
                        await self.bus.publish("agent.orchestrator.trigger", {"row": row})
                except psycopg.Error as exc:
                    logger.warning("trigger outbox unavailable: %s", exc)
                try:
                    await asyncio.wait_for(stop.wait(), POLL_S)
                except TimeoutError:
                    pass
        finally:
            inbox.cancel()
            await asyncio.gather(inbox, *self._busy, return_exceptions=True)

    async def _inbox(self, sub: Any, stop: asyncio.Event) -> None:
        while not stop.is_set():
            item = await sub.get()
            if item is None:
                continue
            row = item[1]["row"]
            task = asyncio.create_task(self._safe(row))
            self._busy.add(task)
            task.add_done_callback(self._busy.discard)

    async def _safe(self, row: dict[str, Any]) -> None:
        try:
            await self.handle(row)
        except Exception as exc:  # never leave a trigger 'running' forever
            logger.exception("trigger %s failed", row.get("id"))
            await self.finish(row["id"], "failed", f"{type(exc).__name__}: {exc}")
