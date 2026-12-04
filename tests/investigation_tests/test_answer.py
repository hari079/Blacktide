"""Answer agent: an LLM answer is shown only if every sentence is grounded in the verified claims it cites."""

from __future__ import annotations

import json
from typing import Any

import pytest
from investigation import answer as ans


def claim(cid: str, text: str, value: Any, section: str = "route") -> dict[str, Any]:
    return {"id": cid, "kind": "count", "text": text, "value": value, "verify": {}, "source": {}, "evidence_ids": [],
            "section": section, "explanation": None}


REPORT = {
    "window": {"name": "24h"},
    "claims": [
        claim("C17", "Anomaly #37353 (ais_gap, medium, open): No AIS position for 259 min (still silent).", {}, "anomalies"),
        claim("C24", "Declared destination 'USBAL>USNYK' broadcast at 2026-11-10T10:37:07Z.", "USBAL>USNYK"),
        claim("C25", "At its last fix the vessel was 26.807 km from the nearest same-direction traffic "
                     "(calibration percentile 0.5361).", {"deviation_km": 26.807}),
        claim("C99", "A claim the validator rejected: 999 knots.", 999),
    ],
    "evidence_table": [{"claim": "C17", "validation": "verified"}, {"claim": "C24", "validation": "verified"},
                       {"claim": "C25", "validation": "verified"}, {"claim": "C99", "validation": "mismatch"}],
    "plain": {"vessels": [{"headline": "GRANDE LAGOS declared its destination as 'USBAL>USNYK'.",
                           "headline_claim_ids": ["C24", "C25"]}]},
}


def js(*sentences: tuple[str, list[str]]) -> str:
    return json.dumps({"sentences": [{"text": t, "facts": f} for t, f in sentences]})


GOOD = js(("No diversion is flagged: it was 26.8 km from the usual routes, which is normal.", ["C25"]),
          ("Its declared destination is 'USBAL>USNYK' (likely Baltimore to New York).", ["C24"]),
          ("It has been silent for 259 min, so its path in that time is not known.", ["C17"]))


class StubLLM:
    model = "stub"

    def __init__(self, *replies: str) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []

    def chat(self, system: str, user: str, temperature: float = 0.2, json_mode: bool = False) -> str:
        assert json_mode
        self.prompts.append(user)
        return self.replies.pop(0)


@pytest.mark.asyncio
async def test_grounded_answer_is_released_with_citations() -> None:
    llm = StubLLM(GOOD)
    r = await ans.answer("Did it divert, and where is it going?", REPORT, llm)
    assert r["status"] == "grounded" and r["cited"] == ["C17", "C24", "C25"]
    assert r["text"].startswith("No diversion is flagged: it was 26.8 km from the usual routes, which is normal. [C25]")
    prompt = llm.prompts[0]
    assert "999" not in prompt and "C99" not in prompt  # unverified claims never reach the model
    assert prompt.index("[C24]") < prompt.index("[C17]")  # the summary's facts come first


@pytest.mark.asyncio
async def test_number_from_another_fact_is_retried_then_withheld() -> None:
    # 259 is a real number, but not in the fact this sentence cites.
    borrowed = js(("It was 259 km off its route.", ["C25"]))
    llm = StubLLM(borrowed, GOOD)
    r = await ans.answer("Did it divert?", REPORT, llm)
    assert r["status"] == "grounded" and len(r["attempts"]) == 2
    assert "not in the facts it cites" in r["attempts"][0]["problems"][0] and "259" in llm.prompts[1]

    late = js(("It arrives at 14:00.", ["C24"]))
    r = await ans.answer("Did it divert?", REPORT, StubLLM(borrowed, late, borrowed))
    assert r["status"] == "withheld" and r["text"] is None and "grounding check" in r["reason"]
    assert len(r["attempts"]) == 3  # the first try and two retries


@pytest.mark.parametrize(("sentences", "problem"), [
    ([], "empty"),
    ([{"text": "It is going to Baltimore.", "facts": []}], "cites no fact"),
    ([{"text": "It is going to Baltimore.", "facts": ["C7"]}], "do not exist"),
    ([{"text": "It went 999 knots.", "facts": ["C99"]}], "not verified"),  # an unverified claim
    ([{"text": "It was 27.4 km away.", "facts": ["C25"]}], "not in the facts"),  # not a rounding of 26.807
])
def test_check_problems(sentences: list[dict[str, Any]], problem: str) -> None:
    verified = [c for c in REPORT["claims"] if c["id"] != "C99"]
    assert any(problem in p for p in ans.check(sentences, verified))


def test_rounding_and_question_numbers_are_allowed() -> None:
    verified = [c for c in REPORT["claims"] if c["id"] != "C99"]
    ok = [{"text": "Over the last 24 hours it stayed about 27 km from the lanes.", "facts": ["C25"]}]
    assert ans.check(ok, verified, "Where was it in the last 24 hours?") == []


def test_parse_accepts_plain_text_with_citations() -> None:
    s = ans.parse("It is bound for 'USBAL>USNYK' [C24]. It was 26.8 km from the lanes [C25].")
    assert s == [{"text": "It is bound for 'USBAL>USNYK'.", "facts": ["C24"]},
                 {"text": "It was 26.8 km from the lanes.", "facts": ["C25"]}]


@pytest.mark.asyncio
async def test_unreachable_model_is_reported_not_raised() -> None:
    class Down:
        model = "down"

        def chat(self, *a: Any) -> str:
            raise ConnectionError("refused")

    r = await ans.answer("q", REPORT, Down())
    assert r["status"] == "unavailable" and "could not be reached" in r["reason"]


def test_saying_none_against_a_positive_count_is_rejected() -> None:
    facts = [claim("C3", "1 of them were rated CRITICAL.", 1, "risk"), claim("C4", "0 of them were rated WARNING.", 0, "risk")]
    for c in facts:
        c["kind"] = "count"
    bad = [{"text": "No tankers are rated critical.", "facts": ["C3"]}]
    assert any("says no/none" in p for p in ans.check(bad, facts))
    assert ans.check([{"text": "None are rated warning.", "facts": ["C4"]}], facts) == []
    # Repeating the count does not rescue it: "No tankers went dark: 338 periods of going silent" is wrong.
    assert any("says no/none" in p for p in ans.check([{"text": "No tankers went dark: 1 went silent.", "facts": ["C3"]}], facts))
    assert ans.check([{"text": "1 is rated critical.", "facts": ["C3"]}], facts) == []


def test_only_or_all_needs_a_count() -> None:
    facts = [claim("C3", "80 of them were rated WARNING.", 80, "risk"), claim("C6", "ALEXANDRIA: risk score 0.6 (WARNING).", 0.6, "risk")]
    facts[0]["kind"], facts[1]["kind"] = "count", "risk"
    assert any("only/all/every" in p for p in ans.check([{"text": "ALEXANDRIA is the only tanker rated warning.", "facts": ["C6"]}], facts))
    assert ans.check([{"text": "80 tankers are rated warning, all below critical.", "facts": ["C3"]}], facts) == []


def test_quoted_text_must_be_in_the_cited_facts() -> None:
    # A real failure: with no destination fact, the model quoted the example destination from its prompt.
    facts = [claim("C23", "At its last fix the vessel was 0.045 km from the nearest same-direction traffic.", 0.045),
             claim("C24", "0 close-encounter findings involve this vessel in the window.", 0),
             claim("C30", "Declared destination 'PRINSES MARGRIETHAVE' broadcast at 2026-11-22T13:02:00Z.",
                   "PRINSES MARGRIETHAVE")]
    bad = [{"text": "Its declared destination is 'USBAL>USNYK'.", "facts": ["C24"]}]
    assert any("quotes 'USBAL>USNYK'" in p for p in ans.check(bad, facts))
    good = [{"text": "The ship's declared destination is 'PRINSES MARGRIETHAVE'.", "facts": ["C30"]}]
    assert ans.check(good, facts) == []
