"""Plain-language answer for non-specialists, built only from verified claims.

Every sentence is produced by a fixed template from one or more claims and cites them. The only
numbers introduced are unit conversions of claim values (nautical miles to metres/km, knots to
km/h, minutes to hours) and rounding. No model writes free text here, so nothing can be invented.
"""

from __future__ import annotations

from typing import Any

WINDOW_WORDS = {"1h": "the last hour", "6h": "the last 6 hours", "24h": "the last 24 hours", "7d": "the last 7 days"}
SEVERITY_WORDS = {"info": "informational", "low": "minor", "medium": "moderate", "high": "serious",
                  "critical": "critical"}
STATUS_WORDS = {"open": "not yet reviewed", "acknowledged": "seen by an analyst",
                "confirmed": "confirmed by an analyst", "dismissed": "dismissed by an analyst as a false alarm"}
TYPE_NAMES = {"collision_risk": ("near-collision warning", "near-collision warnings"),
              "ais_gap": ("period of going silent", "periods of going silent"),
              "position_jump": ("impossible position jump", "impossible position jumps"),
              "rendezvous": ("meeting with another ship at sea", "meetings with other ships at sea"),
              "loitering": ("case of lingering in one area", "cases of lingering in one area"),
              "identity_change": ("change to its identity details", "changes to its identity details"),
              "speed_implausible": ("impossible speed report", "impossible speed reports"),
              "ml_anomaly": ("unusual-behaviour alert from an AI model", "unusual-behaviour alerts from an AI model"),
              "course_reversal": ("sudden turn-back", "sudden turn-backs"),
              "destination_inconsistency": ("destination mismatch", "destination mismatches")}
ABSENCE_WORDS = {"ais_gap": "going silent (switching off its tracker)",
                 "position_jump": "fake or impossible position jumps",
                 "rendezvous": "meetings with other ships at sea", "loitering": "lingering in one area",
                 "speed_implausible": "impossible speeds", "identity_change": "changes to its name or identity"}
FOCUS_TYPES = {"collision": {"collision_risk"}, "ais_gap": {"ais_gap"}, "rendezvous": {"rendezvous"},
               "spoofing": {"position_jump", "identity_change"}, "identity": {"identity_change"},
               "speed": {"speed_implausible"}}
GLOSSARY = {
    "MMSI": "A ship's 9-digit radio ID number, sent with every position report.",
    "IMO": "A ship's permanent registration number; it stays the same if the ship is renamed.",
    "knots": "Ship speed. 1 knot is about 1.85 km/h.",
    "AIS": "The automatic tracking system ships use to broadcast their identity, position and speed.",
    "risk rating": "AquaTrace's overall score from 0 (no concern) to 1 (high concern), combining the warnings and "
                   "AI model signals for the ship.",
}
PER_TYPE_LIMIT = 4


def _dist(nm: float) -> str:
    m = nm * 1852
    if m < 1000:
        return f"about {max(5, round(m / 5) * 5):.0f} m"
    return f"about {m / 1000:.1f} km"


def _dur_min(minutes: float) -> str:
    if minutes < 1:
        return "less than a minute"
    if minutes < 90:
        return f"about {round(minutes)} minute{'s' if round(minutes) != 1 else ''}"
    h, m = divmod(round(minutes), 60)
    return f"about {h} h {m} min" if m else f"about {h} h"


def _kmh(kn: float) -> str:
    return f"{kn:.0f} knots ({kn * 1.852:.0f} km/h)"


def _anomaly_sentence(name: str, d: dict[str, Any], t: str) -> str:
    other = f"ship {d['other_mmsi']}" if d.get("other_mmsi") else "another ship"
    if t == "collision_risk" and d.get("cpa_nm") is not None:
        when = "almost immediately" if (d.get("tcpa_min") or 0) < 0.5 else f"in {_dur_min(d['tcpa_min'])}"
        now = f" They were {_dist(d['current_distance_nm'])} apart when this was spotted." \
            if d.get("current_distance_nm") is not None else ""
        return (f"If {name} and {other} had kept the same speed and heading, they would have passed only "
                f"{_dist(d['cpa_nm'])} apart, {when}.{now}")
    if t == "ais_gap":
        dur = _dur_min(d["duration_s"] / 60) if d.get("duration_s") else "a long period"
        still = " and is still silent" if d.get("ongoing") else ""
        moved = f", moving {_dist(d['distance_nm'])} in the meantime" if d.get("distance_nm") else ""
        return f"It stopped broadcasting its position for {dur}{still}{moved}."
    if t == "position_jump" and d.get("distance_nm") is not None:
        speed = f", which would need a speed of {_kmh(d['implied_speed_knots'])}" \
            if d.get("implied_speed_knots") else ""
        return (f"One reported position was {_dist(d['distance_nm'])} from the previous one{speed}. That is not "
                "physically possible, so the position was probably faulty or falsified.")
    if t == "rendezvous":
        how_close = f"within {_dist(d['min_distance_nm'])} of" if d.get("min_distance_nm") is not None else "close to"
        dur = f" for {_dur_min(d['duration_min'])}" if d.get("duration_min") else ""
        return (f"It stayed {how_close} {other}{dur} away from port. Ships meeting like this can be transferring "
                "cargo or fuel.")
    if t == "loitering":
        area = f" an area {_dist(2 * d['max_radius_nm'])} across" if d.get("max_radius_nm") else " a small area"
        dur = f" for {_dur_min(d['duration_min'])}" if d.get("duration_min") else ""
        return f"It lingered in{area}{dur} without an obvious reason such as a port or anchorage."
    if t == "identity_change" and d.get("field"):
        fld = str(d["field"])
        label = IDENTITY_FIELD_WORDS.get(fld, fld.replace("_", " "))
        before, after = _identity_value(d.get("before")), _identity_value(d.get("after"))
        if before is None or after is None:
            return f"Its broadcast {label} changed."
        return f"Its broadcast {label} changed from '{before}' to '{after}'."
    if t == "ml_anomaly":
        return "An AI model trained on normal ship traffic rated its recent movement as out of the ordinary."
    if t == "course_reversal":
        return "It suddenly reversed its course."
    if t == "destination_inconsistency" and d.get("destination_port"):
        return f"It says it is heading to {d['destination_port']}, but its movement does not match that."
    if t == "speed_implausible":
        return "It reported a speed that a ship of its kind cannot reach."
    return f"A {t.replace('_', ' ')} finding was recorded."


IDENTITY_FIELD_WORDS = {"imo": "IMO number", "name": "name", "call_sign": "call sign",
                        "ship_type_code": "ship type code"}


def _identity_value(v: Any) -> str | None:
    """Detector evidence stores {"value": ..., "observed_at": ...}; older rows hold the bare value."""
    if isinstance(v, dict):
        v = v.get("value")
    if v is None:
        return None
    text = str(v).strip()
    return text or None


def _vessel_block(mmsi: int, claims: list[dict[str, Any]], shared: list[dict[str, Any]], focus: list[str],
                  window: str) -> tuple[dict[str, Any], set[str]]:
    used_terms: set[str] = set()
    ident = {c["verify"]["field"]: c for c in claims if c["kind"] == "identity" and c["verify"].get("type") == "identity"}
    name = str(ident["name"]["value"]).strip() if "name" in ident else f"the vessel (MMSI {mmsi})"
    points: list[dict[str, Any]] = []

    # warnings, focus types first
    anomalies = [c for c in claims if c["kind"] == "anomaly"]
    wanted = set().union(*(FOCUS_TYPES.get(f, set()) for f in focus)) if focus else set()
    by_type: dict[str, list[dict[str, Any]]] = {}
    for c in anomalies:
        by_type.setdefault(c["value"]["type"], []).append(c)
    order = sorted(by_type, key=lambda t: (t not in wanted, -len(by_type[t])))
    for t in order:
        items = by_type[t]
        limit = len(items) if len(items) <= PER_TYPE_LIMIT + 1 else PER_TYPE_LIMIT  # never "...and 1 more"
        single, plural = TYPE_NAMES.get(t, (t.replace("_", " "), t.replace("_", " ") + "s"))
        for c in items[:limit]:
            v = c["value"]
            tag = f"{single[0].upper()}{single[1:]} ({SEVERITY_WORDS.get(v['severity'], v['severity'])}, " \
                  f"{STATUS_WORDS.get(v.get('status', ''), v.get('status') or 'status unknown')})"
            points.append({"group": "warnings", "tone": "alert", "label": tag,
                           "text": _anomaly_sentence(name, v.get("detail") or {}, t), "claim_ids": [c["id"]]})
        if len(items) > limit:
            rest = items[limit:]
            points.append({"group": "warnings", "tone": "alert", "label": None,
                           "text": f"...and {len(rest)} more {plural if len(rest) > 1 else single} like these.",
                           "claim_ids": [c["id"] for c in rest]})

    # what was checked and found clean
    absent = [c for c in claims if c["kind"] == "absence" and c["verify"].get("type") == "anomaly_count"]
    if absent:
        words = [ABSENCE_WORDS.get(c["verify"]["anomaly_type"], c["verify"]["anomaly_type"].replace("_", " "))
                 for c in absent]
        points.append({"group": "clean", "tone": "ok", "label": "Checked and not found",
                       "text": "; ".join(words).capitalize() + ".", "claim_ids": [c["id"] for c in absent]})

    # risk
    risk = next((c for c in claims if c["kind"] == "risk"), None)
    if risk:
        used_terms.add("risk rating")
        points.append({"group": "context", "tone": "info", "label": "Overall risk rating",
                       "text": f"{str(risk['value']['level']).capitalize()} ({float(risk['value']['score']):.2f} on a "
                               "scale from 0 to 1), combining the warnings with AI model signals.",
                       "claim_ids": [risk["id"]]})

    # identity
    if ident:
        parts = [name if "name" in ident else f"MMSI {mmsi}"]
        if "imo" in ident:
            parts.append(f"IMO {ident['imo']['value']}")
            used_terms.add("IMO")
        kind = ident.get("vessel_class", {}).get("value")
        flag = ident.get("flag_country", {}).get("value")
        desc = (f"a {kind} ship" if kind and kind not in ("other", "unknown") else "a ship") + \
            (f" registered in {flag}" if flag else "")
        used_terms.add("MMSI")
        points.append({"group": "context", "tone": "info", "label": "Which ship",
                       "text": f"{', '.join(parts)} is {desc} (MMSI {mmsi}).",
                       "claim_ids": [c["id"] for c in ident.values()]})

    # movement
    metrics = {c["verify"]["metric"]: c for c in claims if c["kind"] == "metric" and c["verify"].get("metric")}
    mv, ids = [], []
    if "distance_nm" in metrics and metrics["distance_nm"]["value"]:
        mv.append(f"travelled {_dist(float(metrics['distance_nm']['value']))}")
        ids.append(metrics["distance_nm"]["id"])
    if "avg_speed_knots" in metrics and metrics["avg_speed_knots"]["value"] is not None:
        mv.append(f"averaged {_kmh(float(metrics['avg_speed_knots']['value']))}")
        ids.append(metrics["avg_speed_knots"]["id"])
    if "max_speed_knots" in metrics and metrics["max_speed_knots"]["value"]:
        mv.append(f"reached up to {_kmh(float(metrics['max_speed_knots']['value']))}")
        ids.append(metrics["max_speed_knots"]["id"])
    if mv:
        used_terms.add("knots")
        points.append({"group": "context", "tone": "info", "label": "Movement",
                       "text": f"In {WINDOW_WORDS.get(window, window)} it {', '.join(mv)}.", "claim_ids": ids})
    calls = [c for c in claims if c["kind"] == "port_call"]
    if calls:
        ports = list(dict.fromkeys(str(c["value"]["port"]) for c in calls))
        points.append({"group": "context", "tone": "info", "label": "Port visits",
                       "text": f"It called at {', '.join(ports)}.", "claim_ids": [c["id"] for c in calls]})
    lane = next((c for c in claims if c["kind"] == "model_output"), None)
    if lane and lane["value"].get("deviation_km") is not None:
        far = float(lane["value"].get("percentile") or 0) >= 95
        points.append({"group": "context", "tone": "alert" if far else "info", "label": "Shipping lanes",
                       "text": f"At its last report it was about {float(lane['value']['deviation_km']):.1f} km from the "
                               "usual routes of ships heading the same way, which is "
                               + ("unusually far." if far else "normal."), "claim_ids": [lane["id"]]})

    # data coverage
    counts = [c for c in claims if c["kind"] == "count" and c["verify"].get("type") == "position_count"]
    reports = next((c for c in counts if not c["verify"].get("suspect_jump")), None)
    jumps = next((c for c in counts if c["verify"].get("suspect_jump")), None)
    outages = next((c for c in shared if c["verify"].get("type") == "outages"), None)
    cov, ids = [], []
    if reports:
        cov.append(f"This answer is based on {reports['value']} position reports from {WINDOW_WORDS.get(window, window)}.")
        ids.append(reports["id"])
    if jumps and jumps["value"]:
        cov.append(f"{jumps['value']} of them were impossible jumps and were set aside.")
        ids.append(jumps["id"])
    if outages and outages["value"]:
        cov.append(f"AquaTrace's own data feed had {outages['value']} outage(s) in this period; silence during those "
                   "times is not blamed on the ship.")
        ids.append(outages["id"])
    if cov:
        points.append({"group": "context", "tone": "info", "label": "How much data", "text": " ".join(cov),
                       "claim_ids": ids})

    # headline
    n_warn = len(anomalies)
    if n_warn:
        kinds = [f"{len(by_type[t])} {TYPE_NAMES.get(t, (t, t))[0 if len(by_type[t]) == 1 else 1]}" for t in order]
        headline = f"{name} has {n_warn} warning{'s' if n_warn > 1 else ''} in {WINDOW_WORDS.get(window, window)}: " \
                   f"{_join(kinds)}."
        if wanted and not wanted & set(by_type):
            asked = _join(sorted({TYPE_NAMES.get(t, (t, t))[1] for t in wanted}))
            headline += f" None of them are {asked}, which is what you asked about."
    else:
        headline = f"No warnings were raised for {name} in {WINDOW_WORDS.get(window, window)}."
    if risk:
        headline += f" Its overall risk rating is {str(risk['value']['level']).lower()}."
    head_ids = [c["id"] for c in anomalies] + ([risk["id"]] if risk else [])

    # A route / destination question is answered first, from the route claims.
    if "route" in focus:
        route, rids = [], []
        dest = next((c for c in claims if c["verify"].get("type") == "static_report"), None)
        if dest and dest["value"]:
            route.append(f"{name} declared its destination as '{str(dest['value']).strip()}'.")
            rids.append(dest["id"])
        else:
            route.append(f"{name} did not broadcast a destination in {WINDOW_WORDS.get(window, window)}.")
        if lane and lane["value"].get("deviation_km") is not None:
            far = float(lane["value"].get("percentile") or 0) >= 95
            route.append(f"At its last report it was about {float(lane['value']['deviation_km']):.1f} km from the usual "
                         "routes of ships heading the same way, which is " + (
                             "unusually far, so it may have left its usual route." if far else
                             "normal, so no diversion from the usual routes is flagged."))
            rids.append(lane["id"])
        else:
            route.append("No shipping-lane model covers its position, so a diversion cannot be judged.")
        gaps = by_type.get("ais_gap", [])
        if gaps:
            route.append("It also went silent for a while, so its path during that time is not known.")
            rids += [c["id"] for c in gaps]
        headline = " ".join(route) + " " + headline
        head_ids = rids + head_ids
    return ({"mmsi": mmsi, "name": name, "headline": headline, "headline_claim_ids": head_ids, "points": points},
            used_terms)


def _join(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def plain_answer(claims: list[dict[str, Any]], focus: list[str], window: str) -> dict[str, Any]:
    """Group verified claims per vessel and render them as short, cited, jargon-free statements."""
    per: dict[int, list[dict[str, Any]]] = {}
    shared: list[dict[str, Any]] = []
    for c in claims:
        m = c["verify"].get("mmsi")
        (per.setdefault(int(m), []) if m is not None else shared).append(c)
    vessels, terms = [], set()
    for mmsi, cs in per.items():
        block, used = _vessel_block(mmsi, cs, shared, focus, window)
        vessels.append(block)
        terms |= used
    return {"vessels": vessels, "glossary": [{"term": t, "meaning": GLOSSARY[t]} for t in GLOSSARY if t in terms],
            "method": "Plain-language rewrite of the verified claims by fixed templates; numbers are the claims' "
                      "own values, only converted to everyday units."}
