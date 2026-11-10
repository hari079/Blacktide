"""Fleet question planning: how a free-text question is read into a scope and routed."""

from __future__ import annotations

import pytest
from investigation import fleet
from investigation.agents import route


@pytest.mark.parametrize(("question", "regions", "classes", "types", "intents"), [
    ("Which tankers went dark near Hormuz today?", ["hormuz"], ["tanker"], ["ais_gap"], ["anomalies"]),
    ("How busy is the North Sea?", ["north_sea"], [], [], ["traffic"]),
    ("How many tankers are in the Red Sea?", ["suez_red_sea"], ["tanker"], [], ["traffic"]),
    ("How many port arrivals at Rotterdam in the last 6 hours?", ["north_sea"], [], [], ["ports"]),
    ("Any ship-to-ship transfers in the Mediterranean this week?", ["mediterranean"], [], ["rendezvous"],
     ["anomalies"]),
    ("Show me fishing boats loitering in the Baltic", ["baltic_sea"], ["fishing"], ["loitering"], ["anomalies"]),
    ("What are the riskiest ferries near Singapore?", ["singapore_malacca"], ["passenger"], [], ["risk"]),
])
def test_plan_words(question: str, regions: list[str], classes: list[str], types: list[str],
                    intents: list[str]) -> None:
    w = fleet.plan_words(question.lower())
    assert (w["regions"], w["classes"], w["types"], w["intents"]) == (regions, classes, types, intents)


@pytest.mark.parametrize(("question", "mmsi", "expected"), [
    ("Which tankers went dark near Hormuz today?", None, "fleet"),
    ("What are the riskiest ships right now?", None, "fleet"),
    ("Did WATCHDOG show signs of spoofing?", None, "vessel"),  # a topic word alone is not a fleet question
    ("Did 477995436 go dark?", None, "vessel"),
    ("Is IMO 9074729 in port?", None, "vessel"),
    ("Is 'NORTHERN TEST' near the Channel?", None, "vessel"),  # a quoted name wins over an area
    ("How busy is the North Sea?", [235070805], "vessel"),  # an MMSI given in the form wins
    ("What happened today?", None, "vessel"),  # tried as a ship name first, then answered for the fleet
])
def test_route(question: str, mmsi: list[int] | None, expected: str) -> None:
    assert route(question, mmsi) == expected


def test_words_match_whole_words_only() -> None:
    assert fleet.plan_words("the sardine harbour report")["classes"] == []  # "sar" class needs "rescue"
    assert fleet.plan_words("a tugboat")["classes"] == ["tug"]
    assert fleet.plan_words("indian ocean")["regions"] == ["india_west_coast"]


def test_live_tolerance_comes_from_the_filters() -> None:
    tol = fleet.live_tolerance
    assert tol({"type": "fleet_vessel_count", "regions": ["north_sea"], "expected": 8930}) == 0  # region is fixed
    assert tol({"type": "fleet_vessel_count", "classes": ["tanker"], "expected": 875}) == 5  # current ship type
    assert tol({"type": "fleet_anomaly_count", "regions": ["hormuz"], "expected": 10}) == 1  # current location
    assert tol({"type": "fleet_anomaly_count", "classes": ["cargo"], "expected": 0}) == 0  # a zero is exact
    assert tol({"type": "fleet_port_call_count", "regions": ["north_sea"], "expected": 50}) == 0  # ports don't move
    assert tol({"type": "fleet_vessel_count", "expected": 100, "tolerance": 99}) == 0  # a claimed tolerance is ignored


def test_every_configured_region_has_words() -> None:
    assert set(fleet.region_table()) <= set(fleet.REGION_ALIASES)
