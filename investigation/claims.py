"""Claims: every factual statement in a report, with its source and a verification spec.

The validator never trusts a claim's ``value``. It executes the ``verify`` spec with its own
database queries. A claim without a verification spec cannot be released.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Any, Literal

ClaimKind = Literal["identity", "count", "timestamp", "position", "anomaly", "risk", "port_call",
                    "metric", "model_output", "absence"]


@dataclass
class Claim:
    id: str
    kind: ClaimKind
    text: str
    value: Any
    verify: dict[str, Any]
    source: dict[str, Any]
    evidence_ids: list[str] = field(default_factory=list)
    section: str = "summary"
    explanation: str | None = None
    evidence: dict[str, Any] | None = None  # the typed EvidenceItem the claim was built from

    @classmethod
    def from_evidence(cls, cid: str, item: Any) -> Claim:
        """A claim is an evidence item with an id: its text is the item's templated statement and its
        verification spec is exactly the item's registered query and parameters."""
        return cls(cid, item.kind, item.statement, item.value, item.to_verify(), item.source,
                   list(item.evidence_ids), item.section, None, item.model_dump())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Claim:
        return cls(**d)


class ClaimBook:
    """Allocates stable claim ids (C1, C2, ...) within one report."""

    def __init__(self) -> None:
        self.claims: list[Claim] = []

    def add(self, kind: ClaimKind, text: str, value: Any, verify: dict[str, Any], source: dict[str, Any],
            section: str, evidence_ids: list[str] | None = None) -> Claim:
        c = Claim(f"C{len(self.claims) + 1}", kind, text, value, verify, source, evidence_ids or [], section)
        self.claims.append(c)
        return c

    def add_item(self, item: Any) -> Claim:
        """Add a typed evidence item as the next claim."""
        c = Claim.from_evidence(f"C{len(self.claims) + 1}", item)
        self.claims.append(c)
        return c


_NUM = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")


def numbers_in(text: str) -> set[str]:
    """Numeric tokens, normalised (trailing zeros dropped), for checking narratives against claims."""
    out = set()
    for tok in _NUM.findall(text):
        try:
            out.add(f"{float(tok):g}")
        except ValueError:
            continue
    return out


def ungrounded_numbers(narrative: str, claims: list[Claim]) -> set[str]:
    """Numbers in a narrative that do not appear in any claim text or value."""
    allowed: set[str] = set()
    for c in claims:
        allowed |= numbers_in(c.text)
        allowed |= numbers_in(str(c.value))
        allowed.add(c.id.lstrip("C"))  # citation markers like [C12]
    return numbers_in(narrative) - allowed
