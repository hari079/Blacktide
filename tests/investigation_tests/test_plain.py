from investigation.plain import plain_answer


def _c(cid, kind, value, verify, section="x"):
    return {"id": cid, "kind": kind, "text": "", "value": value, "verify": verify, "source": {}, "evidence_ids": [],
            "section": section, "explanation": None}


CLAIMS = [
    _c("C1", "identity", "OTTOMANA", {"type": "identity", "mmsi": 249017000, "field": "name", "value": "OTTOMANA"}),
    _c("C2", "identity", 9299214, {"type": "identity", "mmsi": 249017000, "field": "imo", "value": 9299214}),
    _c("C3", "identity", "tanker", {"type": "identity", "mmsi": 249017000, "field": "vessel_class"}),
    _c("C4", "count", 412, {"type": "position_count", "mmsi": 249017000, "expected": 412}),
    _c("C5", "count", 0, {"type": "outages", "expected": 0}),
    _c("C6", "anomaly", {"id": 1130, "type": "collision_risk", "severity": "high", "status": "open",
                         "detail": {"cpa_nm": 0.033, "tcpa_min": 2.6, "current_distance_nm": 0.645,
                                    "other_mmsi": 227689560}},
       {"type": "anomaly", "mmsi": 249017000, "id": 1130}),
    _c("C7", "anomaly", {"id": 1280, "type": "collision_risk", "severity": "high", "status": "acknowledged",
                         "detail": {"cpa_nm": 0.097, "tcpa_min": 0.0, "other_mmsi": 226019840}},
       {"type": "anomaly", "mmsi": 249017000, "id": 1280}),
    _c("C8", "absence", 0, {"type": "anomaly_count", "mmsi": 249017000, "anomaly_type": "identity_change"}),
    _c("C9", "risk", {"score": 0.8213, "level": "high"}, {"type": "risk", "mmsi": 249017000}),
]


def test_plain_answer_is_jargon_free_and_cited() -> None:
    out = plain_answer(CLAIMS, ["risk", "collision"], "24h")
    v = out["vessels"][0]
    assert v["name"] == "OTTOMANA"
    assert v["headline"].startswith("OTTOMANA has 2 warnings in the last 24 hours: 2 near-collision warnings.")
    assert "risk rating is high" in v["headline"]
    first = v["points"][0]
    assert first["claim_ids"] == ["C6"]
    assert "about 60 m apart, in about 3 minutes" in first["text"]  # 0.033 nm -> 61 m, rounded to 5 m
    assert "about 1.2 km apart when this was spotted" in first["text"]
    assert "not yet reviewed" in first["label"]
    assert "almost immediately" in v["points"][1]["text"]
    for p in v["points"]:
        assert p["claim_ids"], p
        for jargon in ("CPA", "TCPA", " nm ", "collision_risk"):
            assert jargon not in p["text"]
    clean = next(p for p in v["points"] if p["group"] == "clean")
    assert clean["claim_ids"] == ["C8"] and "identity" in clean["text"]
    assert {g["term"] for g in out["glossary"]} >= {"MMSI", "IMO", "risk rating"}


def test_focus_not_found_is_said_plainly() -> None:
    out = plain_answer(CLAIMS, ["ais_gap"], "24h")
    assert "None of them are periods of going silent" in out["vessels"][0]["headline"]


def test_no_warnings() -> None:
    out = plain_answer([c for c in CLAIMS if c["kind"] != "anomaly"], [], "6h")
    assert out["vessels"][0]["headline"].startswith("No warnings were raised for OTTOMANA in the last 6 hours.")


def test_identity_change_reads_values_not_raw_evidence() -> None:
    from investigation.plain import _anomaly_sentence
    detail = {"field": "ship_type_code", "before": {"value": 74, "observed_at": "2026-11-01T10:00:00+00:00"},
              "after": {"value": 70, "observed_at": "2026-11-01T12:00:00+00:00"}}
    text = _anomaly_sentence("X", detail, "identity_change")
    assert text == "Its broadcast ship type code changed from '74' to '70'."
    assert "{" not in text and "observed_at" not in text
    # older evidence stored bare values
    assert "'OLD' to 'NEW'" in _anomaly_sentence("X", {"field": "name", "before": "OLD", "after": "NEW"}, "identity_change")
    assert _anomaly_sentence("X", {"field": "imo", "before": {"value": None}}, "identity_change") == \
        "Its broadcast IMO number changed."
