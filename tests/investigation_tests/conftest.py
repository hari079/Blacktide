"""Investigation tests run offline and deterministically: the rule planner and rule reasoner, unless a
test swaps in a fake language model itself."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _rule_reasoners(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_PLANNER", "rules")
    monkeypatch.setenv("AGENT_REASONER", "rules")
    monkeypatch.setenv("AGENT_TRIGGERS", "false")
