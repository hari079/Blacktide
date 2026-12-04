"""Plain-language explanation of findings: facts from evidence, grounded LLM wording."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime

from investigation import explain_anomaly as ex

T = datetime(2026, 12, 4, 11, 0, tzinfo=UTC)


def _a(t: str, ev: dict, i: int = 1) -> dict:
    return {"id": i, "mmsi": 244925209, "type": t, "severity": "medium", "window_start": T, "window_end": T,
            "evidence": ev}


class FakeLLM:
    model = "fake"

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)

    def chat(self, system: str, user: str, temperature: float, json_mode: bool) -> str:
        return self.replies.pop(0)


def test_ml_facts_are_plain_words() -> None:
    fs = ex.facts(_a("ml_anomaly", {"summary": "percentile 0.9993; jerk_abs_mean (p99)", "rule": "Isolation Forest",
                                    "model": {"score": 0.6656, "threshold": 0.54891, "percentile": 0.9993,
                                              "attribution": [{"feature": "jerk_abs_mean", "value": 1.246,
                                                               "training_percentile": 0.992},
                                                              {"feature": "observed_frac", "value": 0.4,
                                                               "training_percentile": 0.04}]}}),
                  {"name": "NORDIC", "vessel_class": "cargo"})
    text = " ".join(f["text"] for f in fs)
    assert [f["id"] for f in fs] == [f"F{i}" for i in range(1, len(fs) + 1)]
    assert "NORDIC (cargo)" in text and "0.666" in text and "99.93%" in text
    assert "how abruptly the speed kept changing was 1.25, higher than 99.2%" in text
    assert "40%, lower than 96%" in text
    assert "jerk_abs_mean" not in text and "Isolation Forest" not in text  # no jargon for the model to copy


def test_collision_facts_keep_one_number_each() -> None:
    fs = ex.facts(_a("collision_risk", {"other_mmsi": 413079000,
                                        "cpa": {"cpa_nm": 0.219, "tcpa_min": 7.8, "current_distance_nm": 0.504},
                                        "this_fix": {"lat": 1.2, "lon": 103.8, "sog": 8.8},
                                        "other_fix": {"lat": 1.21, "lon": 103.9, "sog": 12.3}}))
    texts = [f["text"] for f in fs]
    assert any("closest approach will be 0.219 nautical miles" in t for t in texts)
    assert any("7.8 minutes away" in t for t in texts)
    assert any("Right now the two ships are 0.504" in t for t in texts)


def test_grounded_explanation_is_cached_and_cites_facts() -> None:
    a = _a("ais_gap", {"duration_s": 12240, "threshold_s": 11340, "ongoing": True,
                       "coverage_vessels_nearby": 93, "last_known": {"lat": 40.8, "lon": 14.2}}, i=901)
    reply = json.dumps({"sentences": [{"text": "The ship sent no reports for 204 minutes.", "facts": ["F2"]},
                                      {"text": "93 other ships were received nearby.", "facts": ["F6"]}]})
    out = asyncio.run(ex.explain(a, None, FakeLLM(reply)))
    assert out["status"] == "grounded" and out["cited"] == ["F2", "F6"] and "[F2]" in out["text"]
    assert asyncio.run(ex.explain(a, None, FakeLLM())) is out  # cached: no second model call


def test_invented_number_is_withheld_after_retries() -> None:
    a = _a("ais_gap", {"duration_s": 12240, "threshold_s": 11340}, i=902)
    bad = json.dumps({"sentences": [{"text": "It was silent for 500 minutes.", "facts": ["F2"]}]})
    out = asyncio.run(ex.explain(a, None, FakeLLM(bad, bad, bad)))
    assert out["status"] == "withheld" and out["text"] is None and "500" in out["reason"]
    assert out["facts"]  # the facts are still there for the operator


def test_model_down_still_returns_facts() -> None:
    class Down:
        model = "x"

        def chat(self, *a: object) -> str:
            raise ConnectionError("ollama not running")

    out = asyncio.run(ex.explain(_a("loitering", {"duration_min": 120, "max_radius_nm": 0.3,
                                                  "mean_sog_knots": 0.4}, i=903), None, Down()))
    assert out["status"] == "unavailable" and "Ollama" in out["reason"]
    assert any("120 minutes" in f["text"] for f in out["facts"])
