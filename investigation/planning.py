"""The Planner's execution plan: a small DAG of specialist tasks written for each question.

The language model gets the specialists' input/output contracts and writes a plan such as::

    {"tasks": [{"id": "T1", "agent": "route_intelligence", "vessel": "V1", "purpose": "did it divert?"},
               {"id": "T2", "agent": "analytics", "vessel": "V1", "purpose": "did it slow down?"},
               {"id": "T3", "agent": "fleet", "question": "Are ships in the North Sea slowing down?",
                "purpose": "is the whole fleet slowing?"}],
     "unsupported": ["weather"]}

``ExecutionPlan`` validates it with Pydantic before the Orchestrator signs a single message: known
agents only, vessel references that exist, fleet tasks with a question, unique ids, dependencies
that exist and no cycles. Guardrails then add what every ship investigation needs (data quality,
to interpret silences). If the model is off, unreachable or writes an invalid plan twice, the
rule planner writes the plan from the same contracts.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from investigation import fleet

SpecialistName = Literal["data_quality", "analytics", "route_intelligence", "fleet"]
VESSEL_AGENTS = ("data_quality", "analytics", "route_intelligence")
# The specialist a question's topic cannot be answered without (topics as in agents.FOCUS_WORDS).
TOPIC_AGENT = {"route": "route_intelligence", "port_call": "route_intelligence", "rendezvous": "route_intelligence",
               "collision": "route_intelligence", "speed": "analytics", "spoofing": "analytics", "ais_gap": "analytics",
               "risk": "analytics"}
PLANNER_TIMEOUT_S = 30.0

CONTRACTS: list[dict[str, Any]] = [
    {"agent": "data_quality", "input": {"vessel": "V-reference"},
     "output": "EvidenceItem[]: report counts, first/last fix, reporting interval, silences, feed outages, identity",
     "use_for": "is the data complete, did it go silent, who is the ship"},
    {"agent": "analytics", "input": {"vessel": "V-reference"},
     "output": "EvidenceItem[]: distance, speeds, stops, AIS gaps, recorded warnings (spoofing jumps, dark periods, "
               "loitering, rendezvous, identity changes), fused risk score",
     "use_for": "speed or slowing down, behaviour, spoofing, going dark, risk"},
    {"agent": "route_intelligence", "input": {"vessel": "V-reference"},
     "output": "EvidenceItem[]: port calls, declared destination, distance from usual lanes, close encounters, "
               "other ships near a stop at sea",
     "use_for": "route, diversion, destination, port visits, meeting other ships"},
    {"agent": "fleet", "input": {"question": "<the area / ship-type part of the analyst's question, in their words>"},
     "output": "EvidenceItem[]: active ship counts, warnings by type, risk levels, port arrivals, speed extremes",
     "use_for": "anything about many ships, an area or a type of ship"},
]


class PlanTask(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^T\d{1,2}$")
    agent: SpecialistName
    vessel: str | None = Field(default=None, pattern=r"^V\d$")
    question: str | None = Field(default=None, min_length=3, max_length=300)
    depends_on: list[str] = Field(default_factory=list, max_length=6)
    purpose: str = Field(default="", max_length=300)

    @model_validator(mode="after")
    def _inputs(self) -> PlanTask:
        if self.agent == "fleet":
            if not self.question:
                raise ValueError(f"{self.id}: a fleet task needs a question")
            self.vessel = None
        elif not self.vessel:
            raise ValueError(f"{self.id}: a {self.agent} task needs a vessel reference")
        return self


class ExecutionPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[PlanTask] = Field(min_length=1, max_length=12)
    unsupported: list[str] = Field(default_factory=list, max_length=6)

    @model_validator(mode="after")
    def _dag(self) -> ExecutionPlan:
        ids = [t.id for t in self.tasks]
        if len(set(ids)) != len(ids):
            raise ValueError("task ids must be unique")
        known = set(ids)
        for t in self.tasks:
            missing = [d for d in t.depends_on if d not in known]
            if missing:
                raise ValueError(f"{t.id} depends on unknown task(s) {missing}")
            if t.id in t.depends_on:
                raise ValueError(f"{t.id} depends on itself")
        self.waves()  # raises on a cycle
        return self

    def waves(self) -> list[list[PlanTask]]:
        """Topological levels: every task in a wave only depends on earlier waves, so a wave runs in parallel."""
        left = {t.id: t for t in self.tasks}
        done: set[str] = set()
        out: list[list[PlanTask]] = []
        while left:
            ready = [t for t in left.values() if set(t.depends_on) <= done]
            if not ready:
                raise ValueError(f"the plan has a cycle among {sorted(left)}")
            out.append(ready)
            for t in ready:
                done.add(t.id)
                del left[t.id]
        return out


def validate_plan(raw: Any, vessel_refs: list[str]) -> ExecutionPlan:
    """Schema, references and de-duplication. Raises ``ValueError`` with every problem found."""
    plan = ExecutionPlan.model_validate(raw)
    bad = [t.id for t in plan.tasks if t.vessel and t.vessel not in vessel_refs]
    if bad:
        raise ValueError(f"task(s) {bad} refer to vessels not in {vessel_refs or 'the question'}")
    seen: dict[tuple[str, str | None, str | None], str] = {}
    keep: list[PlanTask] = []
    alias: dict[str, str] = {}
    for t in plan.tasks:  # the same agent on the same input twice is one task
        k = (t.agent, t.vessel, (t.question or "").strip().lower() or None)
        if k in seen:
            alias[t.id] = seen[k]
            continue
        seen[k] = t.id
        keep.append(t)
    for t in keep:
        t.depends_on = sorted({alias.get(d, d) for d in t.depends_on} - {t.id})
    return ExecutionPlan(tasks=keep, unsupported=plan.unsupported)


def _next_id(tasks: list[PlanTask]) -> str:
    return f"T{max((int(t.id[1:]) for t in tasks), default=0) + 1}"


def guardrails(plan: ExecutionPlan, vessel_refs: list[str],
               question: str | None = None) -> tuple[ExecutionPlan, list[str]]:
    """Add what the answer cannot be trusted without, and remove fleet-wide work a question about named
    ships does not ask for. Returns the plan and what was changed and why."""
    notes = []
    tasks = list(plan.tasks)
    if vessel_refs and question is not None and not (wants_fleet(question) or fleet.is_fleet_question(question)):
        extra = [t for t in tasks if t.agent == "fleet"]
        if extra and len(extra) < len(tasks):
            gone = {t.id for t in extra}
            tasks = [t.model_copy(update={"depends_on": [d for d in t.depends_on if d not in gone]})
                     for t in tasks if t.id not in gone]
            notes.append(f"Removed fleet task(s) {sorted(gone)}: the question asks about the named ship only.")
    for ref in vessel_refs:
        mine = [t for t in tasks if t.vessel == ref]
        if not mine:
            for a in VESSEL_AGENTS:
                tasks.append(PlanTask(id=_next_id(tasks), agent=a, vessel=ref,  # type: ignore[arg-type]
                                      purpose="every named ship is investigated"))
            notes.append(f"{ref} was named but not planned for; added the three ship specialists.")
            continue
        if question is not None:
            from investigation.agents import focus_of

            for topic in focus_of(question):
                need = TOPIC_AGENT.get(topic)
                if need and not any(t.agent == need for t in tasks if t.vessel == ref):
                    tasks.append(PlanTask(id=_next_id(tasks), agent=need, vessel=ref,  # type: ignore[arg-type]
                                          purpose=f"the question is about {topic.replace('_', ' ')}"))
                    notes.append(f"Added {need.replace('_', ' ')} for {ref}: the question is about "
                                 f"{topic.replace('_', ' ')}, which only that agent's tools can check.")
        if not any(t.agent == "data_quality" for t in mine):
            tasks.append(PlanTask(id=_next_id(tasks), agent="data_quality", vessel=ref,
                                  purpose="coverage and identity, needed to interpret any finding"))
            notes.append(f"Added data quality for {ref}: whether data is complete decides how any silence or "
                         "finding is read.")
    return ExecutionPlan(tasks=tasks, unsupported=plan.unsupported), notes


def wants_fleet(question: str | None) -> bool:
    """Whether a question that names a ship also asks about other ships, an area's traffic or a type."""
    q = (question or "").lower()
    w = fleet.plan_words(q)
    return bool(w["classes"]) or bool(re.search(r"\b(fleet|(?<!near )(?<!to )(?<!with )(?<!met )other (ships|vessels)|all (ships|vessels)|"
                                                r"every (ship|vessel)|ships in|vessels in|traffic in)\b", q))


def rule_plan(question: str | None, vessels: list[dict[str, Any]], fleet_only: bool) -> ExecutionPlan:
    """The plan written from the contracts without a language model."""
    tasks: list[dict[str, Any]] = []
    for i, _ in enumerate(vessels):
        for a in VESSEL_AGENTS:
            tasks.append({"id": f"T{len(tasks) + 1}", "agent": a, "vessel": f"V{i + 1}",
                          "purpose": {"data_quality": "coverage and identity", "analytics": "movement and warnings",
                                      "route_intelligence": "route, ports and encounters"}[a]})
    if fleet_only or not vessels or wants_fleet(question):
        tasks.append({"id": f"T{len(tasks) + 1}", "agent": "fleet", "question": question or "Overview",
                      "purpose": "the area / ship-type part of the question"})
    no_data = [topic for topic, words in fleet.NO_DATA.items() if fleet._has((question or "").lower(), words)]
    return ExecutionPlan.model_validate({"tasks": tasks, "unsupported": no_data})


SYSTEM = """You are the planner of a maritime intelligence system that only has AIS data (ship positions,
speeds, courses, identities) and analytics derived from it. Split the analyst's question into tasks for
these specialist agents:

{contracts}

Rules:
{targets}
- Only plan what the question needs. Tasks with no "depends_on" run in parallel.
- Parts that need other data (weather, cargo, crew, owners, prices, intentions) go in "unsupported" as
  one or two words each; do not plan tasks for them.
Reply with JSON only:
{{"tasks": [{{"id": "T1", "agent": "...", "vessel": "V1", "purpose": "..."}},
            {{"id": "T2", "agent": "fleet", "question": "...", "purpose": "..."}}],
  "unsupported": []}}"""


def planner_mode() -> str:
    return "rules" if os.environ.get("AGENT_PLANNER", "llm").lower() in ("rules", "off", "0", "false") else "llm"


async def llm_plan(question: str, vessels: list[dict[str, Any]], window: str, llm: Any) -> tuple[ExecutionPlan,
                                                                                              list[dict[str, Any]]]:
    """Ask the model for a plan; one retry with the validation errors. Returns the plan and the attempts."""
    refs = [f"V{i + 1}" for i in range(len(vessels))]
    named = "; ".join(f"V{i + 1} = {v.get('name') or 'unnamed'} (MMSI {v['mmsi']})" for i, v in enumerate(vessels))
    contracts = CONTRACTS if vessels else [c for c in CONTRACTS if c["agent"] == "fleet"]
    targets = (f'- A ship task uses "vessel": one of {refs}. Add a fleet task only if the question also asks about '
               "other ships, an area's traffic or a type of ship; its \"question\" is short and self-contained "
               "(copy the area and ship type from the analyst's question)." if vessels else
               '- No ship was named, so every task is a fleet task with a "question": a short self-contained question '
               'about an area, a ship type or the whole fleet. Never use "vessel".')
    system = SYSTEM.format(contracts=json.dumps(contracts, indent=1), targets=targets)
    user = (f"Question: {question}\nShips named in it: {named or 'none'}\nTime window: {window}\n\n"
            "Write the plan.")
    attempts: list[dict[str, Any]] = []
    for _ in range(2):
        raw = await asyncio.wait_for(asyncio.to_thread(llm.chat, system, user, 0.1, True), PLANNER_TIMEOUT_S)
        try:
            plan = validate_plan(json.loads(raw), refs)
            attempts.append({"ok": True})
            return plan, attempts
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            problem = str(exc).replace("\n", " ")[:400]
            attempts.append({"ok": False, "problem": problem})
            user += f"\n\nYour plan was rejected: {problem}\nPrevious plan: {raw[:1500]}\nWrite a corrected plan."
    raise ValueError("the model's plan failed validation twice: " + attempts[-1]["problem"])


async def make_plan(question: str | None, vessels: list[dict[str, Any]], window: str, fleet_only: bool,
                    llm: Any | None = None) -> dict[str, Any]:
    """Plan, validate, apply guardrails. Returns {"plan", "source", "notes", "attempts"}."""
    refs = [f"V{i + 1}" for i in range(len(vessels))]
    attempts: list[dict[str, Any]] = []
    source, notes = "rules", []
    plan: ExecutionPlan | None = None
    if question and planner_mode() == "llm":
        from investigation.react import reasoner_breaker

        if reasoner_breaker.allow():
            try:
                if llm is None:
                    from ship_analytics.llm import LLMProvider

                    llm = LLMProvider()
                plan, attempts = await llm_plan(question, vessels, window, llm)
                reasoner_breaker.success()
                source = "llm"
            except Exception as exc:  # fall back to the rule planner; say why
                if not isinstance(exc, ValueError):
                    reasoner_breaker.failure()
                notes.append(f"Language-model plan not used ({type(exc).__name__}: {str(exc)[:160]}); the rule "
                             "planner wrote the plan.")
        else:
            notes.append("Language model paused after recent failures; the rule planner wrote the plan.")
    if plan is None:
        plan = rule_plan(question, vessels, fleet_only)
    if fleet_only and any(t.vessel for t in plan.tasks):  # no ship was resolved: nothing to bind V-refs to
        plan = ExecutionPlan(tasks=[t for t in plan.tasks if not t.vessel] or rule_plan(question, [], True).tasks,
                             unsupported=plan.unsupported)
    if not vessels and not any(t.agent == "fleet" for t in plan.tasks):
        plan = rule_plan(question, [], True)
        notes.append("The plan had no task for the question; the rule planner wrote it.")
    plan, added = guardrails(plan, refs, question)
    return {"plan": plan, "source": source, "notes": notes + added, "attempts": attempts}
