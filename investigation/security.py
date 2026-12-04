"""Zero-trust primitives for the agent pipeline.

* Every inter-agent message is a signed envelope: HMAC-SHA256 over a canonical JSON
  encoding, with a per-agent key derived from a master secret (``AGENT_SIGNING_SECRET``,
  falling back to the JWT secret). Agents never share keys.
* Receivers verify signature, freshness (+-60 s), single use (nonce cache) and that the
  sender may send that message kind to that recipient (allow-list).
* A circuit breaker guards external calls (the optional LLM).
* Quotas cap tool calls per agent per investigation; handlers run under a timeout.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from collections import OrderedDict
from dataclasses import asdict, dataclass, field
from typing import Any


class SecurityError(Exception):
    pass


# (sender, recipient, kind) triples that are allowed. Anything else is rejected.
ALLOWED: set[tuple[str, str, str]] = {
    ("orchestrator", "planner", "plan"),
    ("orchestrator", "answer", "answer"),
    ("orchestrator", "fleet", "assess"),
    ("orchestrator", "data_quality", "assess"),
    ("orchestrator", "analytics", "assess"),
    ("orchestrator", "route_intelligence", "assess"),
    ("orchestrator", "investigation", "draft"),
    ("orchestrator", "explainability", "explain"),
    ("orchestrator", "validator", "validate"),
    ("orchestrator", "reporting", "render"),
    ("planner", "orchestrator", "result"),
    ("answer", "orchestrator", "result"),
    ("fleet", "orchestrator", "result"),
    ("data_quality", "orchestrator", "result"),
    ("analytics", "orchestrator", "result"),
    ("route_intelligence", "orchestrator", "result"),
    ("investigation", "orchestrator", "result"),
    ("explainability", "orchestrator", "result"),
    ("validator", "orchestrator", "result"),
    ("reporting", "orchestrator", "result"),
    # dynamic planning: the planner writes a task DAG for the question
    ("orchestrator", "planner", "plan_dag"),
    # self-correction: the validator's discrepancies go back to the investigation agent, which drops the
    # claim or has the specialist that produced it re-run the tool
    ("orchestrator", "investigation", "validation_failed"),
    ("orchestrator", "investigation", "revise"),
    ("orchestrator", "data_quality", "requery"),
    ("orchestrator", "analytics", "requery"),
    ("orchestrator", "route_intelligence", "requery"),
    ("orchestrator", "fleet", "requery"),
    # event-driven triggers: data agents may ask the orchestrator for an automatic investigation
    ("data.dark", "orchestrator", "trigger"),
    ("data.vessels", "orchestrator", "trigger"),
    ("data.rendezvous", "orchestrator", "trigger"),
    ("data.fleet", "orchestrator", "trigger"),
}
TRIGGER_SENDERS = sorted(s for s, r, k in ALLOWED if k == "trigger")


def master_secret() -> bytes:
    secret = os.environ.get("AGENT_SIGNING_SECRET") or os.environ.get("JWT_SECRET") or \
        os.environ.get("SHIP_JWT_SECRET")
    if not secret:
        try:  # the same .env-backed settings the API uses
            from services.api.v1.config import get_api_settings

            js = get_api_settings().jwt_secret
            secret = js.get_secret_value() if js else None
        except Exception:  # settings invalid in this process; fall through to the error below
            secret = None
    if not secret or len(secret) < 32:
        raise SecurityError("AGENT_SIGNING_SECRET (or JWT_SECRET) of >= 32 chars is required to sign agent messages")
    return secret.encode()


def agent_key(master: bytes, agent: str) -> bytes:
    return hmac.new(master, f"aquatrace-agent:{agent}".encode(), hashlib.sha256).digest()


@dataclass
class Envelope:
    sender: str
    recipient: str
    kind: str
    investigation_id: str
    payload: dict[str, Any]
    reply_to: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    ts: float = field(default_factory=time.time)
    nonce: str = field(default_factory=lambda: secrets.token_hex(12))
    sig: str = ""

    def canonical(self) -> bytes:
        body = {k: v for k, v in asdict(self).items() if k != "sig"}
        return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()

    def payload_sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.payload, sort_keys=True, default=str).encode()).hexdigest()


def sign(env: Envelope, key: bytes) -> Envelope:
    env.sig = hmac.new(key, env.canonical(), hashlib.sha256).hexdigest()
    return env


class Verifier:
    def __init__(self, master: bytes, max_skew_s: float = 60.0, nonce_cache: int = 100_000) -> None:
        self.master = master
        self.max_skew_s = max_skew_s
        self._seen: OrderedDict[str, None] = OrderedDict()
        self._cache = nonce_cache

    def verify(self, env: Envelope, expected_recipient: str) -> None:
        if env.recipient != expected_recipient:
            raise SecurityError(f"message for {env.recipient} delivered to {expected_recipient}")
        if (env.sender, env.recipient, env.kind) not in ALLOWED:
            raise SecurityError(f"{env.sender} may not send '{env.kind}' to {env.recipient}")
        expected = hmac.new(agent_key(self.master, env.sender), env.canonical(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, env.sig):
            raise SecurityError(f"bad signature on message {env.id} from {env.sender}")
        if abs(time.time() - env.ts) > self.max_skew_s:
            raise SecurityError(f"stale message {env.id} ({time.time() - env.ts:.0f}s old)")
        if env.nonce in self._seen:
            raise SecurityError(f"replayed message {env.id}")
        self._seen[env.nonce] = None
        if len(self._seen) > self._cache:
            self._seen.popitem(last=False)


class CircuitOpen(Exception):
    pass


class CircuitBreaker:
    """Opens after ``threshold`` consecutive failures; half-opens after ``cooldown_s``."""

    def __init__(self, threshold: int = 3, cooldown_s: float = 60.0) -> None:
        self.threshold, self.cooldown_s = threshold, cooldown_s
        self.failures = 0
        self.opened_at: float | None = None

    def allow(self) -> bool:
        if self.opened_at is None:
            return True
        if time.monotonic() - self.opened_at >= self.cooldown_s:
            return True  # half-open: one trial call
        return False

    def success(self) -> None:
        self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        self.failures += 1
        if self.failures >= self.threshold:
            self.opened_at = time.monotonic()

    @property
    def state(self) -> str:
        return "closed" if self.opened_at is None else ("half_open" if self.allow() else "open")


class QuotaExceeded(Exception):
    pass


@dataclass
class Quota:
    max_tool_calls: int
    used: int = 0

    def take(self, n: int = 1) -> None:
        if self.used + n > self.max_tool_calls:
            raise QuotaExceeded(f"tool-call quota of {self.max_tool_calls} exhausted")
        self.used += n


# Tool calls per agent per investigation (shared by all of an agent's tasks); a specialist that reaches its
# quota stops and passes on what it gathered. Timeouts cover the language-model steps.
AGENT_QUOTAS = {"orchestrator": 30, "planner": 8, "answer": 3, "fleet": 30, "data_quality": 20, "analytics": 30,
                "route_intelligence": 30, "investigation": 10, "explainability": 8, "validator": 400, "reporting": 5}
AGENT_TIMEOUT_S = {"orchestrator": 300, "planner": 75, "answer": 180, "fleet": 120, "data_quality": 120,
                   "analytics": 150, "route_intelligence": 150, "investigation": 30, "explainability": 15,
                   "validator": 60, "reporting": 30}
