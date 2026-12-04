"""Plain-language explanation of one finding (anomaly) for the Anomalies tab.

Two layers, so an operator never has to read the raw evidence JSON:

* ``facts(anomaly)``: the evidence rewritten as short numbered facts (F1, F2, ...) in plain words, built by code
  from the stored evidence. Always available.
* ``explain(anomaly)``: the local LLM (Ollama) explains the finding from those facts only. Its sentences go
  through the same grounding check as the investigation answer: each sentence cites facts, and every number must
  come from the facts it cites. If the check fails twice more, or the model is down, nothing is invented: the
  facts are still shown and the reason is given.
"""

from __future__ import annotations

import asyncio
import math
import re
import time
from datetime import datetime
from typing import Any

from investigation import answer as ans

FEATURE_LABEL = {
    "sog_mean": "average speed (knots)",
    "sog_std": "how much the speed varied (knots)",
    "sog_max": "top speed (knots)",
    "accel_abs_mean": "average change in speed per minute (knots)",
    "accel_abs_max": "largest change in speed within one minute (knots)",
    "jerk_abs_mean": "how abruptly the speed kept changing",
    "turn_abs_mean": "average turn per minute (degrees)",
    "turn_abs_max": "sharpest turn within one minute (degrees)",
    "cog_change_std": "how erratic the course was",
    "straightness": "how straight the path was (1 = a straight line)",
    "gyration_km": "how spread out the positions were (km)",
    "speed_mismatch": "gap between the reported speed and the speed implied by the positions (knots)",
    "log_dist_coast_km": "distance from the coast (log scale)",
    "log_dist_port_km": "distance from the nearest port (log scale)",
    "hour_sin": "time of day",
    "hour_cos": "time of day",
    "observed_frac": "share of the 30 minutes covered by position reports",
    "fixes_per_hour": "position reports per hour",
}
TYPE_LABEL = {
    "ml_anomaly": "unusual behaviour flagged by the machine-learning model",
    "position_jump": "an impossible jump in the reported position",
    "ais_gap": "a period with no AIS position reports",
    "collision_risk": "a risk of collision with another ship",
    "rendezvous": "a meeting at sea with another ship",
    "loitering": "loitering (staying in a small area for a long time)",
    "identity_change": "a change in the ship's broadcast identity",
    "speed_implausible": "an impossible speed",
    "speed_unusual_for_class": "a speed unusual for this type of ship",
    "sudden_speed_change": "a sudden change of speed",
    "course_reversal": "a sudden reversal of course",
    "zigzag": "a zig-zag course",
    "destination_inconsistency": "a course that does not fit the declared destination",
    "imo_conflict": "the same IMO number used by two ships far apart",
    "mmsi_collision": "one MMSI apparently used by two transmitters",
}
SYSTEM = """You explain one automatic finding about a ship to a port or coast-guard operator who is not a data
specialist. You get numbered facts (F1, F2, ...) taken from the finding's evidence.

Write 2 to 4 short sentences in plain English:
1. What was detected, in everyday words.
2. Why it was flagged: name the one or two main drivers (facts starting "Main driver", or the key
   measurement) in plain words, with their numbers and how they compare with normal.
3. Optionally, what the operator could check next, phrased as a suggestion ("It may be worth checking ...").
Rules:
- Use ONLY the facts. Each sentence lists the ids of the facts it uses.
- Every number in a sentence must be copied from the facts that sentence cites (rounding is fine).
- Do not use technical names such as jerk_abs_mean, percentile or isolation forest; use the plain wording.
- Never state reasons or intentions as fact. Do not say "only", "all" or "every".
- Keep each number with the words its fact uses for it (a closest-approach distance is not the current distance).
- Do not repeat the technical detection rule; explain in everyday words.

Reply with JSON only, in this form (placeholders show the shape; never copy them):
{"sentences": [{"text": "<what was detected>", "facts": ["F1"]}, {"text": "<why, with a number from F3>", "facts": ["F3"]}]}"""

_CACHE: dict[int, dict[str, Any]] = {}
_CACHE_MAX = 500


def _n(v: Any, digits: int = 3) -> str:
    """A number written with up to ``digits`` significant digits (0.54891 -> 0.549, 243.6 -> 244)."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    if f == 0 or not math.isfinite(f):
        return "0" if f == 0 else str(f)
    d = max(0, digits - 1 - int(math.floor(math.log10(abs(f)))))
    s = f"{f:.{d}f}"
    return s.rstrip("0").rstrip(".") if "." in s else s


def _t(v: Any) -> str | None:
    if not v:
        return None
    try:
        dt = v if isinstance(v, datetime) else datetime.fromisoformat(str(v).replace(" ", "T"))
    except ValueError:
        return None
    return dt.strftime("%d %b %H:%M UTC")


def _pos(p: Any) -> str:
    if not isinstance(p, dict) or p.get("lat") is None:
        return ""
    s = f"at {_n(p['lat'], 5)}, {_n(p['lon'], 5)}"
    if p.get("sog") is not None:
        s += f", speed {_n(p['sog'])} knots"
    if p.get("cog") is not None:
        s += f", course {_n(p['cog'])} degrees"
    if _t(p.get("t")):
        s += f" ({_t(p.get('t'))})"
    return s


def _pct(p: float) -> str:
    """Where a value sits among normal windows, in words."""
    if p >= 0.5:
        return f"higher than {_n(p * 100)}% of normal 30-minute windows"
    return f"lower than {_n((1 - p) * 100)}% of normal 30-minute windows"


def facts(a: dict[str, Any], vessel: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """The evidence of anomaly ``a`` as plain numbered facts."""
    ev = a.get("evidence") or {}
    t = a["type"]
    out: list[str] = []
    who = (vessel or {}).get("name") or f"MMSI {a['mmsi']}"
    cls = (vessel or {}).get("vessel_class")
    out.append(f"{who}{f' ({cls})' if cls and cls != 'unknown' else ''} was flagged for "
               f"{TYPE_LABEL.get(t, t.replace('_', ' '))}, severity {a.get('severity')}, between "
               f"{_t(a.get('window_start'))} and {_t(a.get('window_end'))}.")

    if t == "ml_anomaly":
        m = ev.get("model") or {}
        if m.get("score") is not None:
            out.append(f"Its anomaly score was {_n(m['score'])}.")
            out.append(f"The alert threshold is {_n(m.get('threshold'))}, set so that about 1% of normal behaviour "
                       "is flagged.")
        if m.get("percentile") is not None:
            out.append(f"This behaviour is more unusual than {_n(float(m['percentile']) * 100, 4)}% of the normal "
                       f"30-minute windows used to calibrate the model.")
        for x in (m.get("attribution") or [])[:4]:
            f, v, p = x.get("feature", ""), x.get("value"), x.get("training_percentile")
            if f.startswith("class_"):
                out.append(f"The ship type ({f[6:]}) also contributed: this type is rare in the training data.")
                continue
            label = FEATURE_LABEL.get(f, f.replace("_", " "))
            val = f"{_n(float(v) * 100)}%" if f == "observed_frac" and v is not None else _n(v)
            out.append(f"Main driver: {label} was {val}" + (f", {_pct(float(p))}." if p is not None else "."))
    elif t == "position_jump":
        out.append(f"Last normal position {_pos(ev.get('from'))}.")
        out.append(f"Next reported position {_pos(ev.get('to'))}.")
        out.append(f"The reported position jumped {_n(ev.get('distance_nm'))} nautical miles.")
        out.append(f"Covering that distance in the time between reports would need {_n(ev.get('implied_speed_knots'))} "
                   "knots, while ships rarely exceed 30 knots.")
    elif t == "ais_gap":
        if ev.get("duration_s") is not None:
            out.append(f"It sent no position reports for {_n(float(ev['duration_s']) / 60)} minutes.")
            out.append(f"For this kind of ship in this area, a silence longer than "
                       f"{_n(float(ev.get('threshold_s') or 0) / 60)} minutes is unusual.")
        out.append(f"Last report before the silence {_pos(ev.get('last_known'))}.")
        if ev.get("resumed"):
            out.append(f"Reports resumed {_pos(ev.get('resumed'))}.")
        elif ev.get("ongoing"):
            out.append("The ship is still silent.")
        if ev.get("coverage_vessels_nearby") is not None:
            out.append(f"{ev['coverage_vessels_nearby']} other ships nearby were received during the silence, so "
                       "the receivers were working.")
        if ev.get("distance_nm") is not None:
            out.append(f"It moved {_n(ev['distance_nm'])} nautical miles while silent"
                       + (f" (average {_n(ev.get('implied_speed_knots'))} knots)." if ev.get("implied_speed_knots") else "."))
    elif t == "collision_risk":
        c = ev.get("cpa") or {}
        out.append(f"The other ship is MMSI {ev.get('other_mmsi')}.")
        if c:
            out.append(f"If neither ship changes speed or course, their closest approach will be "
                       f"{_n(c.get('cpa_nm'))} nautical miles.")
            out.append(f"That closest approach is {_n(c.get('tcpa_min'))} minutes away.")
            out.append(f"Right now the two ships are {_n(c.get('current_distance_nm'))} nautical miles apart.")
        lim = re.search(r"CPA < ([\d.]+) nm.*?TCPA <= ([\d.]+) min", str(ev.get("rule") or ""))
        if lim:
            out.append(f"A warning is raised when two moving ships are expected to pass closer than {_n(lim.group(1))} "
                       f"nautical miles within {_n(lim.group(2))} minutes.")
        out.append(f"This ship {_pos(ev.get('this_fix'))}.")
        out.append(f"Other ship {_pos(ev.get('other_fix'))}.")
    elif t == "rendezvous":
        out.append(f"The other ship is MMSI {ev.get('other_mmsi')}.")
        out.append(f"The two ships stayed within {_n(ev.get('min_distance_nm'))} nautical miles of each other for "
                   f"{_n(ev.get('duration_min'))} minutes, from {_t(ev.get('start'))} to {_t(ev.get('end'))}.")
        p = ev.get("params") or {}
        if p:
            out.append(f"The rule flags two ships within {_n(p.get('rendezvous_nm'))} nautical miles, both slower than "
                       f"{_n(p.get('rendezvous_max_sog_knots'))} knots, for at least "
                       f"{_n(float(p.get('rendezvous_min_s') or 0) / 60)} minutes.")
    elif t == "loitering":
        out.append(f"It stayed within {_n(ev.get('max_radius_nm'))} nautical miles of one point for "
                   f"{_n(ev.get('duration_min'))} minutes at an average speed of {_n(ev.get('mean_sog_knots'))} knots, "
                   f"from {_t(ev.get('start'))} to {_t(ev.get('end'))}.")
    elif t in ("speed_implausible", "speed_unusual_for_class"):
        out.append(f"Peak reported speed {_pos(ev.get('peak'))}.")
        if ev.get("limit_knots") is not None:
            out.append(f"The limit for this type of ship is {_n(ev['limit_knots'])} knots.")
    elif t in ("sudden_speed_change", "course_reversal", "destination_inconsistency"):
        out.append(f"Before: {_pos(ev.get('from'))}.")
        out.append(f"After: {_pos(ev.get('to'))}.")
        d = ev.get("destination_port")
        if isinstance(d, dict):
            out.append(f"Declared destination {d.get('name') or d.get('n')}, {_n(ev.get('distance_to_port_nm'))} "
                       "nautical miles away.")
    elif t == "identity_change":
        out.append(f"The {str(ev.get('field', 'identity')).replace('_', ' ')} changed from '{ev.get('before')}' to "
                   f"'{ev.get('after')}'.")
    elif t == "imo_conflict":
        o = ev.get("other") or {}
        out.append(f"IMO {ev.get('imo')} was also broadcast by MMSI {o.get('mmsi')}, {_n(ev.get('distance_nm'))} "
                   "nautical miles away.")
    elif t == "zigzag" and ev.get("turns") is not None:
        out.append(f"It made {ev['turns'] if not isinstance(ev['turns'], list) else len(ev['turns'])} sharp turns.")
    return [{"id": f"F{i}", "text": s, "kind": "fact", "value": None, "section": "evidence"}
            for i, s in enumerate(out, 1)]


async def explain(a: dict[str, Any], vessel: dict[str, Any] | None = None, llm: Any | None = None) -> dict[str, Any]:
    """Facts plus an LLM explanation that passed the grounding check (cached per anomaly)."""
    if a["id"] in _CACHE:
        return _CACHE[a["id"]]
    fs = facts(a, vessel)
    t0 = time.perf_counter()
    if llm is None:
        from ship_analytics.llm import LLMProvider

        llm = LLMProvider()
    user = "Facts about the finding:\n" + "\n".join(f"[{f['id']}] {f['text']}" for f in fs)
    base = {"facts": fs, "model": getattr(llm, "model", None)}

    async def chat(prompt: str, temperature: float) -> str:
        return await asyncio.to_thread(llm.chat, SYSTEM, prompt, temperature, True)

    try:
        raw = await chat(user, 0.1)
        sentences = ans.parse(raw)
        problems = ans.check(sentences, fs)
        for _ in range(ans.RETRIES):
            if not problems:
                break
            raw = await chat(f"{user}\n\nYour previous answer was rejected:\n- " + "\n- ".join(problems)
                             + f"\n\nPrevious answer:\n{raw}\n\nWrite it again as JSON, fixing these problems.", 0.4)
            sentences = ans.parse(raw)
            problems = ans.check(sentences, fs)
    except Exception as exc:  # Ollama not running: the facts still explain the finding
        return {**base, "status": "unavailable", "text": None, "cited": [], "ms": round((time.perf_counter() - t0) * 1000),
                "reason": f"The local language model could not be reached ({type(exc).__name__}). Start Ollama for an "
                          "explanation; the facts below are taken directly from the evidence."}
    ms = round((time.perf_counter() - t0) * 1000)
    if problems:
        out = {**base, "status": "withheld", "text": None, "cited": [], "ms": ms,
               "reason": "The model's explanation did not pass the grounding check (" + "; ".join(problems[:3])
                         + "), so it is not shown. The facts below are taken directly from the evidence."}
    else:
        out = {**base, "status": "grounded", "text": ans.render(sentences), "ms": ms,
               "cited": sorted({f for s in sentences for f in s["facts"]}, key=lambda x: int(x[1:])),
               "reason": "Every sentence cites the facts below, and every number comes from the facts it cites."}
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[a["id"]] = out
    return out
