"""Typed evidence passed between agents.

Specialists never hand prose to the Investigation agent. Every finding is an ``EvidenceItem``:
which metric, its value, the registered query that re-derives it (``sql_query_id``), the exact
parameters that query runs with, the time window and a confidence. The Investigation agent
accepts nothing else (unknown fields, unknown query ids and statements whose numbers are not in
the item are rejected), and the Validator re-executes ``sql_query_id`` with ``params`` and
compares, so it stays fully deterministic.

``statement`` is the sentence a tool renders from the item by a fixed template, never text from
a language model; its numbers must come from ``value`` or ``params``.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# Registered queries the Validator can re-execute, with the confidence of what they return:
# 1.0 for a stored record read back exactly, lower for values derived by recomputation or models.
SQL_QUERIES: dict[str, dict[str, Any]] = {
    "identity": {"confidence": 1.0, "what": "a field of the vessel's registry row"},
    "position_count": {"confidence": 1.0, "what": "count of position reports in a window"},
    "fix_at": {"confidence": 1.0, "what": "a position report at a given time"},
    "outages": {"confidence": 0.9, "what": "AquaTrace ingestion outages (minute buckets with no data)"},
    "recompute": {"confidence": 0.95, "what": "trajectory metric recomputed from raw positions"},
    "anomaly": {"confidence": 1.0, "what": "a stored anomaly record"},
    "anomaly_count": {"confidence": 1.0, "what": "count of anomaly records in a window"},
    "risk": {"confidence": 0.85, "what": "a stored fused risk score (model output)"},
    "risk_absent": {"confidence": 1.0, "what": "no risk score stored for the vessel"},
    "port_call": {"confidence": 1.0, "what": "a stored port call"},
    "static_report": {"confidence": 1.0, "what": "a declared destination broadcast"},
    "lane_recompute": {"confidence": 0.8, "what": "lane-model deviation re-scored from the input fix"},
    "speed_fix": {"confidence": 1.0, "what": "a reported speed at a given time"},
    "nearby_vessels": {"confidence": 0.95, "what": "other vessels reporting within a radius of a point"},
    "fleet_vessel_count": {"confidence": 0.9, "what": "distinct vessels reporting (live-data tolerance)"},
    "fleet_anomaly_count": {"confidence": 0.9, "what": "anomaly records in scope (live-data tolerance)"},
    "fleet_risk_count": {"confidence": 0.9, "what": "vessels by latest risk level (live-data tolerance)"},
    "fleet_port_call_count": {"confidence": 0.9, "what": "port arrivals in scope (live-data tolerance)"},
    "fleet_speed": {"confidence": 0.9, "what": "speed reports beyond a threshold (live-data tolerance)"},
}
KINDS = ("identity", "count", "timestamp", "position", "anomaly", "risk", "port_call", "metric", "model_output",
         "absence")
# Parameters that are the claimed result rather than what identifies the measurement.
_RESULT_KEYS = {"type", "expected", "value", "score", "level", "deviation_km", "lat", "lon", "cog", "name",
                "port_name", "knots", "found", "others", "version", "model", "window"}
_NUM = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")


class TimeWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: str | None = None
    end: str | None = None


class EvidenceItem(BaseModel):
    """One verifiable finding. Nothing else crosses from a specialist to the Investigation agent."""

    model_config = ConfigDict(extra="forbid")
    metric_name: str = Field(pattern=r"^[a-z0-9_.:\-\[\]=,+ ]{2,160}$")
    value: Any
    sql_query_id: str
    params: dict[str, Any]
    time_window: TimeWindow | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    kind: str
    section: str
    statement: str = Field(min_length=3, max_length=600)
    agent: str
    tool: str
    tool_args: dict[str, Any] = Field(default_factory=dict)
    source: dict[str, Any] = Field(default_factory=dict)
    evidence_ids: list[str] = Field(default_factory=list)

    @field_validator("sql_query_id")
    @classmethod
    def _registered(cls, v: str) -> str:
        if v not in SQL_QUERIES:
            raise ValueError(f"unregistered sql_query_id {v!r}")
        return v

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in KINDS:
            raise ValueError(f"unknown claim kind {v!r}")
        return v

    @model_validator(mode="after")
    def _statement_grounded(self) -> EvidenceItem:
        bad = statement_numbers_not_in(self.statement, [self.value, self.params, self.time_window])
        if bad:
            raise ValueError(f"statement has numbers not in the item: {sorted(bad)[:5]}")
        return self

    def to_verify(self) -> dict[str, Any]:
        return {"type": self.sql_query_id, **self.params}

    @property
    def key(self) -> tuple[str, Any]:
        """What identifies the measurement, so a re-run tool's fresh item can replace a failed one."""
        return self.metric_name, self.params.get("mmsi")


def _tokens(x: Any) -> set[str]:
    out: set[str] = set()
    if isinstance(x, dict):
        for v in x.values():
            out |= _tokens(v)
    elif isinstance(x, (list, tuple, set)):
        for v in x:
            out |= _tokens(v)
    elif isinstance(x, BaseModel):
        out |= _tokens(x.model_dump())
    elif x is not None and not isinstance(x, bool):
        out |= {t for t in _NUM.findall(str(x))}
    return out


def _dec(tok: str) -> Decimal | None:
    try:
        return Decimal(tok)
    except InvalidOperation:
        return None


def statement_numbers_not_in(statement: str, sources: list[Any]) -> set[str]:
    """Numbers in the statement that are neither in the sources nor a rounding of one of them."""
    have = set().union(*(_tokens(s) for s in sources))
    have_d = [d for d in (_dec(t) for t in have) if d is not None]
    bad = set()
    for tok in _NUM.findall(statement):
        if tok in have:
            continue
        d = _dec(tok)
        if d is None:
            continue
        exp = d.as_tuple().exponent
        places = max(0, -exp) if isinstance(exp, int) else 0
        q = Decimal(1).scaleb(-places)
        if any(abs(h) == abs(d) or h.quantize(q) == d or (h * 1).normalize() == d.normalize() for h in have_d
               if abs(h) < Decimal("1e15")):
            continue
        bad.add(tok)
    return bad


def metric_name_for(verify: dict[str, Any]) -> str:
    """A stable name for what a verification spec measures (the claimed result excluded)."""
    t = verify.get("type", "unknown")
    if t == "identity":
        return f"identity.{verify.get('field')}"
    if t == "recompute":
        return f"trajectory.{verify.get('metric')}"
    if t == "position_count":
        return "positions.suspect_jump_count" if verify.get("suspect_jump") else "positions.count"
    if t == "anomaly":
        return f"anomaly.{verify.get('anomaly_type')}.{verify.get('id')}"
    if t == "port_call":
        return f"port_call.{verify.get('id')}"
    if t == "static_report":
        return f"destination.{verify.get('observed_at')}"
    if t == "anomaly_count":
        types = verify.get("anomaly_types") or [verify.get("anomaly_type")]
        return "anomalies." + "+".join(str(x) for x in types) + ".count"
    if t == "speed_fix":
        return f"speed.{verify.get('mmsi')}.{verify.get('t')}"
    if str(t).startswith("fleet_"):  # filters identify a fleet count; only the claimed result is excluded
        keys = sorted(k for k in verify if k not in ("type", "expected", "start", "end", "port_name", "threshold"))
    else:
        keys = sorted(k for k in verify if k not in _RESULT_KEYS and k not in ("start", "end", "mmsi", "t",
                                                                                 "computed_at", "observed_at",
                                                                                 "arrival"))
    quals = ",".join(f"{k}={_short(verify[k])}" for k in keys)
    return f"{t}[{quals}]" if quals else str(t)


def _short(v: Any) -> str:
    if isinstance(v, dict) and "source" in v:  # a circle around a named place
        return f"{v['source']}.{v.get('id')}.r{int(float(v.get('radius_m') or 0))}m"
    if isinstance(v, (list, tuple)):
        return "+".join(str(x) for x in v) or "all"
    return str(v)


def _window(verify: dict[str, Any]) -> TimeWindow | None:
    if verify.get("start") or verify.get("end"):
        return TimeWindow(start=verify.get("start"), end=verify.get("end"))
    for k in ("t", "observed_at", "computed_at", "arrival"):
        if verify.get(k):
            return TimeWindow(start=verify[k], end=verify[k])
    return None


def from_draft(d: dict[str, Any], tool_args: dict[str, Any] | None = None,
               metric_name: str | None = None) -> EvidenceItem:
    """Turn a tool's claim draft (text + verify spec) into a typed evidence item."""
    verify = dict(d["verify"])
    qid = verify.pop("type")
    conf = SQL_QUERIES.get(qid, {}).get("confidence", 0.5)
    if qid == "anomaly" and isinstance(d.get("value"), dict) and d["value"].get("score") is not None:
        conf = round(min(conf, float(d["value"]["score"])), 3)
    src = d.get("source") or {}
    name = metric_name or d.get("metric") or metric_name_for(d["verify"])
    return EvidenceItem(metric_name=name.lower(), value=d["value"],
                        sql_query_id=qid, params=verify, time_window=_window(d["verify"]), confidence=conf,
                        kind=d["kind"], section=d["section"], statement=d["text"], agent=src.get("agent", "?"),
                        tool=src.get("tool", "?"), tool_args=tool_args or {}, source=src,
                        evidence_ids=d.get("evidence_ids") or [])


def accept(items: list[dict[str, Any]]) -> tuple[list[EvidenceItem], list[dict[str, Any]]]:
    """Validate raw items at the Investigation agent's door: (accepted, rejected-with-reason)."""
    ok, bad = [], []
    for raw in items:
        try:
            ok.append(EvidenceItem.model_validate(raw))
        except Exception as exc:  # pydantic.ValidationError, but never let one item sink the batch
            bad.append({"metric_name": raw.get("metric_name") if isinstance(raw, dict) else None,
                        "agent": raw.get("agent") if isinstance(raw, dict) else None,
                        "reason": " ".join(str(exc).split())[:300]})
    return ok, bad
