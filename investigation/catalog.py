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
     "role": "Receives the question, decides whether it is about named ships or the fleet, freezes the time "
             "window, and passes work along. It talks to every other agent and is the only one that does.",
     "tools": ["vessels (name, MMSI and IMO lookup)"]},
    {"id": "planner", "name": "Planner", "stage": 1, "lane": "fleet",
     "role": "Reads a fleet question into a scope: area, ship types, warning types, topic, port and time. "
             "Declines questions no grounded tool can check, and says why.",
     "tools": ["config/regions.yaml", "ports"]},
    {"id": "fleet", "name": "Fleet", "stage": 2, "lane": "fleet",
     "role": "Answers the scope: traffic counts, warnings, risk ratings, speeds and port arrivals across "
             "an area or the whole fleet.",
     "tools": ["vessel_positions", "anomalies", "risk_history", "port_calls"]},
    {"id": "data_quality", "name": "Data quality", "stage": 2, "lane": "vessel",
     "role": "Checks how much data there is for a ship: report counts, gaps, faulty jumps, and outages in "
             "AquaTrace's own feed, so silence is not blamed on the ship.",
     "tools": ["vessel_positions", "vessels"]},
    {"id": "analytics", "name": "Analytics", "stage": 2, "lane": "vessel",
     "role": "Measures a ship's movement (distance, speeds, stops, gaps) and gathers its warnings and risk "
             "score.",
     "tools": ["analytics.service", "anomalies", "risk_scores"]},
    {"id": "route_intelligence", "name": "Route intelligence", "stage": 2, "lane": "vessel",
     "role": "Looks at where a ship went: port calls, declared destination, distance from usual shipping "
             "lanes, and close encounters.",
     "tools": ["port_calls", "vessel_static_history", "lane model", "anomalies"]},
    {"id": "investigation", "name": "Investigation", "stage": 3, "lane": "both",
     "role": "Turns the specialists' findings into numbered claims (C1, C2, ...) and an answer focused on "
             "the question. It adds no new facts.",
     "tools": []},
    {"id": "explainability", "name": "Explainability", "stage": 4, "lane": "both",
     "role": "Attaches the 'why' to each warning, risk and model claim from its own evidence: which rule or "
             "model, and the criterion it used.",
     "tools": []},
    {"id": "validator", "name": "Validator", "stage": 5, "lane": "both",
     "role": "Re-checks every claim with its own database queries and recomputation. Any mismatch blocks "
             "the report; nothing unverified is released.",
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
     "role": "Receives live AIS messages from AISStream for 15 regions and publishes them to Kafka."},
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


def links() -> list[dict[str, str]]:
    """Message routes the security layer allows, request direction only (replies mirror them)."""
    return [{"from": s, "to": r, "kind": k} for s, r, k in sorted(ALLOWED) if s == "orchestrator"]


def investigation_agents() -> list[dict[str, Any]]:
    return [{**a, "quota": AGENT_QUOTAS.get(a["id"]), "timeout_s": AGENT_TIMEOUT_S.get(a["id"])}
            for a in INVESTIGATION_AGENTS]
