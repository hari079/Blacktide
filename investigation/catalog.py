"""What each agent is for, in plain words, plus the always-on data agents that feed them.

Used by ``GET /api/v1/agents/activity`` and the Agents tab. The links between investigation agents
are read from the security allow-list, so the picture can never drift from what is enforced.
"""

from __future__ import annotations

from typing import Any

from investigation.security import AGENT_QUOTAS, AGENT_TIMEOUT_S, ALLOWED

# stage: column in the pipeline picture (0 = left). lane: which questions the agent works on.
INVESTIGATION_AGENTS: list[dict[str, Any]] = [
    {"id": "orchestrator", "name": "Orchestrator", "stage": 0, "lane": "both",
     "role": "Receives the question (or a data agent's signed trigger), resolves the ships it names, freezes the "
             "time window, validates the Planner's task graph and runs it wave by wave. It routes failed claims "
             "back for correction (at most 2 rounds). It is the only agent that talks to the others.",
     "tools": ["vessels (name, MMSI and IMO lookup)"]},
    {"id": "planner", "name": "Planner", "stage": 1, "lane": "both",
     "role": "Writes an execution plan for each question: a graph of specialist tasks (which agent, on which ship "
             "or area, after which other task), using the local LLM and the agents' input/output contracts. The "
             "plan is validated with Pydantic before any message is sent; a rule planner takes over if the model "
             "fails. It also reads fleet questions into a scope, and names parts no AIS data can answer.",
     "tools": ["local LLM (Ollama)", "agent contracts", "config/regions.yaml", "ports"]},
    {"id": "fleet", "name": "Fleet", "stage": 2, "lane": "fleet",
     "role": "Answers the area or ship-type part of a question. It decides which of its tools to call (traffic, "
             "warnings, risk ratings, port arrivals, speed extremes) in a budgeted reason-and-act loop.",
     "tools": ["vessel_positions", "anomalies", "risk_history", "port_calls"]},
    {"id": "data_quality", "name": "Data quality", "stage": 2, "lane": "vessel",
     "role": "Checks how much data there is for a ship: report counts, silences, faulty jumps and outages in "
             "AquaTrace's own feed. It looks for feed outages only when the ship was silent.",
     "tools": ["vessel_positions", "vessels"]},
    {"id": "analytics", "name": "Analytics", "stage": 2, "lane": "vessel",
     "role": "Measures a ship's movement first, then decides what else to read: its recorded warnings, its "
             "reception gaps if there were any, and its risk score when warnings or risk are in question.",
     "tools": ["analytics.service", "anomalies", "risk_scores"]},
    {"id": "route_intelligence", "name": "Route intelligence", "stage": 2, "lane": "vessel",
     "role": "Inspects the track first. A stop at sea leads it to look for ships nearby (a possible ship-to-ship "
             "transfer); a stop in port to the port calls; a diversion question to destination and lane distance. "
             "A straight track with nothing to check ends the loop early.",
     "tools": ["port_calls", "vessel_static_history", "lane model", "anomalies"]},
    {"id": "investigation", "name": "Investigation", "stage": 3, "lane": "both",
     "role": "Accepts only typed evidence items (metric, value, query id, parameters, window, confidence) and "
             "turns them into numbered claims. When the validator rejects a claim it drops it, or has the specialist "
             "re-run the tool that produced it, and sends the revision back for validation.",
     "tools": []},
    {"id": "explainability", "name": "Explainability", "stage": 4, "lane": "both",
     "role": "Attaches the 'why' to each warning, risk and model claim from its own evidence: which rule or "
             "model, and the criterion it used.",
     "tools": []},
    {"id": "validator", "name": "Validator", "stage": 5, "lane": "both",
     "role": "Re-executes each claim's registered query with the exact parameters logged in its evidence item, "
             "with its own SQL. Discrepancies go back for correction; anything still wrong after two rounds "
             "blocks the report.",
     "tools": ["own SQL", "raw positions", "model re-scoring"]},
    {"id": "reporting", "name": "Reporting", "stage": 6, "lane": "both",
     "role": "Builds the final report: the plain-language answer, sections, evidence table and PDF.",
     "tools": []},
    {"id": "answer", "name": "Answer (LLM)", "stage": 7, "lane": "both",
     "role": "After validation, a local language model writes a direct answer to the exact question from the "
             "verified facts only. Every number and citation is checked; an answer that fails is withheld.",
     "tools": ["local LLM (Ollama)", "verified claims"]},
]

# Always-on agents that collect and analyse the data the investigation agents read.
DATA_AGENTS: list[dict[str, Any]] = [
    {"id": "producer", "name": "Receiver", "kind": "ingestion", "every_s": 5,
     "role": "Receives live AIS messages from Open Waters for 15 regions and publishes them to Kafka."},
    {"id": "writer", "name": "Writer", "kind": "ingestion", "every_s": 5,
     "role": "Validates each message, stores positions in TimescaleDB, and passes clean data on."},
    {"id": "spark", "name": "Stream processor", "kind": "spark", "every_s": 120,
     "role": "Spark job computing 5-minute rolling traffic metrics from the clean stream."},
    {"id": "baselines", "name": "Baselines", "kind": "analytics", "every_s": 1800,
     "role": "Learns what normal reporting looks like per area, used to judge gaps fairly."},
    {"id": "vessels", "name": "Vessel analytics", "kind": "analytics", "every_s": 120,
     "role": "Analyses each active ship's track and runs the warning detectors."},
    {"id": "dark", "name": "Dark-ship watch", "kind": "analytics", "every_s": 600,
     "role": "Looks for ships that stopped reporting where they should have been heard."},
    {"id": "pairs", "name": "Encounters", "kind": "analytics", "every_s": 120,
     "role": "Finds pairs of ships on a collision course."},
    {"id": "rendezvous", "name": "Meetings at sea", "kind": "analytics", "every_s": 600,
     "role": "Finds ships meeting away from port, which can mean ship-to-ship transfers."},
    {"id": "fleet", "name": "Fleet metrics", "kind": "analytics", "every_s": 600,
     "role": "Computes fleet-wide statistics for the dashboard."},
    {"id": "zones", "name": "Zones", "kind": "analytics", "every_s": 120,
     "role": "Checks ships entering or leaving watched zones."},
    {"id": "ml", "name": "Risk scoring", "kind": "ml", "every_s": 600,
     "role": "Scores every active ship with the promoted AI models and fuses the results into a risk rating."},
]


TRIGGERS_BY_DATA_AGENT = {"dark": ["ais_gap"], "vessels": ["position_jump"], "fleet": ["imo_conflict"],
                          "rendezvous": ["rendezvous"]}


def links() -> list[dict[str, str]]:
    """Message routes the security layer allows, request direction only (replies mirror them)."""
    return [{"from": s, "to": r, "kind": k} for s, r, k in sorted(ALLOWED) if s == "orchestrator"]


def investigation_agents() -> list[dict[str, Any]]:
    from investigation.react import tool_catalog

    tools = tool_catalog()
    return [{**a, "quota": AGENT_QUOTAS.get(a["id"]), "timeout_s": AGENT_TIMEOUT_S.get(a["id"]),
             "tool_specs": tools.get(a["id"], [])} for a in INVESTIGATION_AGENTS]
