"""Fleet-wide questions: a planner that reads the question, and grounded tools that answer it.

The vessel pipeline answers questions about one to five named ships. Everything else ("which
tankers went dark near Hormuz?", "how busy is the North Sea?", "riskiest ships right now?")
comes here. The planner turns the question into a ``Scope`` (regions, vessel classes, anomaly
types, time window and intents) with fixed word lists, so its choices are explainable. Each tool
then returns claim drafts whose ``verify`` specs the validator re-runs with its own SQL.

Counts are frozen at the investigation's ``end``: rows received, detected or computed after it
are excluded, so a re-count a few seconds later gives the same number while data keeps arriving.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from ingest.regions import load_regions
from investigation.tools import Conn, Draft, draft, evidence_detail, fmt_t, rows

ROOT = Path(__file__).resolve().parents[1]
SEVERITY_RANK = {"critical": 5, "high": 4, "medium": 3, "low": 2, "info": 1}
RISK_LOOKBACK = "2 days"  # a vessel's rating counts if it was computed in the 2 days before the end

# -- vocabulary ---------------------------------------------------------------------------------
REGION_ALIASES: dict[str, tuple[str, ...]] = {
    "english_channel": ("english channel", "the channel", "dover", "la manche", "solent"),
    "danish_straits": ("danish strait", "danish waters", "denmark", "kattegat", "skagerrak", "oresund", "øresund"),
    "north_sea": ("north sea", "rotterdam", "german bight"),
    "baltic_sea": ("baltic", "gulf of finland", "gulf of bothnia"),
    "mediterranean": ("mediterranean", "the med", "med sea", "gibraltar", "aegean", "adriatic"),
    "suez_red_sea": ("red sea", "suez", "bab el mandeb", "bab-el-mandeb", "gulf of aden"),
    "hormuz": ("hormuz", "persian gulf", "arabian gulf", "gulf of oman"),
    "india_west_coast": ("india", "mumbai", "arabian sea", "india west coast", "indian west coast", "india's west coast",
                         "west coast of india", "indian ocean"),
    "singapore_malacca": ("singapore", "malacca", "strait of malacca"),
    "south_china_sea": ("south china sea", "hong kong", "taiwan strait"),
    "japan_korea": ("japan", "korea", "sea of japan", "tsushima"),
    "australia_east": ("australia", "sydney", "brisbane", "coral sea"),
    "us_east_coast": ("us east coast", "east coast", "new york", "chesapeake"),
    "us_gulf": ("gulf of mexico", "us gulf", "houston", "new orleans"),
    "us_west_coast": ("us west coast", "west coast", "los angeles", "san francisco", "seattle"),
}
CLASS_WORDS: dict[str, tuple[str, ...]] = {
    "tanker": ("tanker", "oil ship", "lng carrier", "chemical carrier"),
    "cargo": ("cargo", "container", "bulk carrier", "bulker", "freighter", "merchant"),
    "passenger": ("passenger", "ferry", "ferries", "cruise"),
    "fishing": ("fishing", "trawler"),
    "tug": ("tug", "towing"),
    "pleasure": ("yacht", "pleasure", "leisure", "sailboat", "sailing boat"),
    "military": ("military", "naval", "navy", "warship"),
    "sar": ("search and rescue", "rescue"),
}
TYPE_WORDS: dict[str, tuple[str, ...]] = {
    "ais_gap": ("dark", "gap", "silent", "switched off", "turned off", "transponder", "disappear", "vanish"),
    "position_jump": ("spoof", "jump", "teleport", "fake position", "false position", "manipulat"),
    "identity_change": ("spoof", "identity", "name change", "renamed", "changed name", "flag change"),
    "imo_conflict": ("imo conflict", "duplicate imo", "identity"),
    "mmsi_collision": ("mmsi collision", "duplicate mmsi", "shared mmsi"),
    "rendezvous": ("meet", "rendezvous", "transfer", "ship-to-ship", "ship to ship", "sts", "alongside"),
    "collision_risk": ("collision", "collide", "near miss", "near-miss", "close call", "cpa"),
    "loitering": ("loiter", "linger", "circling", "hanging around", "idle"),
    "zigzag": ("zigzag", "zig-zag", "erratic"),
    "course_reversal": ("u-turn", "turn back", "turned back", "reversal", "reversed"),
    "speed_implausible": ("impossible speed", "implausible speed"),
    "speed_unusual_for_class": ("speeding", "too fast", "unusual speed"),
    "sudden_speed_change": ("sudden speed", "speed change", "accelerat", "decelerat"),
    "destination_inconsistency": ("destination",),
    "ml_anomaly": ("ai model", "machine learning", "model flagged"),
}
INTENT_WORDS: dict[str, tuple[str, ...]] = {
    "risk": ("risk", "riskiest", "dangerous", "suspicious", "threat", "concern", "watch list", "watchlist"),
    "ports": ("port", "harbour", "harbor", "berth", "arriv", "called at", "calls at", "docked", "moored"),
    "anomalies": ("anomal", "alert", "warning", "incident", "flagged", "unusual", "odd behaviour", "odd behavior"),
    "traffic": ("busy", "busiest", "traffic", "active", "density", "present", "operating", "vessels in",
                "ships in", "boats in"),
    "speed": ("fastest", "quickest", "slowest", "highest speed", "top speed", "max speed", "maximum speed",
              "lowest speed", "how fast", "knots", "speed of", "travelling at", "traveling at", "moving at",
              "slowing", "slowed down", "speeding up", "average speed"),
}
SLOW_WORDS = ("slowest", "lowest speed")
# Topics AquaTrace has no data for: such questions are declined with the reason, never guessed at.
NO_DATA: dict[str, tuple[str, ...]] = {
    "weather or sea conditions": ("weather", "wind", "wave", "storm", "rain", "temperature", "forecast", "visibility"),
    "fuel use or emissions": ("fuel", "emission", "co2", "carbon"),
    "crew or people on board": ("crew", "captain", "sailor", "people on board", "persons on board", "onboard"),
    "ship owners, operators or companies": ("owner", "owns", "who own", "owned by", "company", "operator",
                                            "charterer", "manager"),
    "what a ship is carrying": ("carrying", "cargo on board", "what cargo", "freight on board", "loaded with"),
    "prices, rates or costs": ("price", "cost", "freight rate", "charter rate", "how much money"),
    "sanctions or legal status": ("sanction", "blacklist", "embargo", "illegal", "legal status"),
}
# A question with no recognised topic gets an overview only if it asks for one.
OVERVIEW_WORDS = ("what happened", "happening", "going on", "overview", "summary", "summarise", "summarize",
                  "status", "situation", "anything", "update", "report", "news", "latest", "today")
CAPABILITIES = [
    "How busy an area is, and which types of ship are there",
    "Warnings: ships going dark, impossible position jumps, meetings at sea, near-collisions, loitering, "
    "identity changes, unusual speed and more",
    "The highest-risk ships, by area or ship type",
    "The fastest or slowest ships right now or over a period",
    "Port arrivals, the busiest ports, or arrivals at a named port",
    "Everything about one ship: give its MMSI, IMO or name in quotes",
]
SUGGESTIONS = ["Which ships are the fastest in the North Sea right now?", "How busy is the Mediterranean today?",
               "Which tankers went dark this week?", "What are the riskiest ships near Singapore?",
               "Port arrivals at Rotterdam in the last 6 hours"]
# "How many ..." asks for a count of whatever else the question is about; alone it means traffic.
COUNT_WORDS = ("how many", "number of", "count")
FLEET_HINTS = ("which", "what ships", "what vessels", "any ship", "any vessel", "ships", "vessels", "boats",
               "fleet", "area", "region", "top", "most", "all ", "fastest", "slowest", "highest", "lowest")
NOW_PATTERN = r"\b(right now|now|currently|at the moment|at present)\b"
WINDOW_PATTERNS = (("1h", r"\b(last|past|previous) hour\b|\b1 ?h(ou)?r?\b|\b60 min"),
                   ("6h", r"\b6 ?h(ou)?r?s?\b|\bsix hours\b"),
                   ("7d", r"\bweek\b|\b7 ?d(ay)?s?\b|\bseven days\b"),
                   ("24h", r"\btoday\b|\b24 ?h(ou)?r?s?\b|\b(last|past) day\b|\byesterday\b"))
CLASS_LABEL = {"tanker": "tankers", "cargo": "cargo ships", "passenger": "passenger ships", "fishing": "fishing boats",
               "tug": "tugs", "pleasure": "pleasure craft", "military": "military vessels",
               "sar": "search-and-rescue vessels", "other": "other vessels"}


def _has(q: str, words: tuple[str, ...]) -> bool:
    return any(re.search(r"(?<![a-z])" + re.escape(w), q) for w in words)


@dataclass
class Scope:
    regions: list[str] = field(default_factory=list)
    classes: list[str] = field(default_factory=list)
    anomaly_types: list[str] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    window: str = "24h"
    ports: list[dict[str, Any]] = field(default_factory=list)
    reading: list[str] = field(default_factory=list)  # how the planner read the question, shown to the user
    speed_now: bool = False  # speed questions without a period look at the last 15 minutes
    slowest: bool = False
    unsupported: str | None = None  # why the question cannot be answered with grounded tools
    near: dict[str, Any] | None = None  # a circle around a named place ("near Shingu"); replaces regions

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@lru_cache(maxsize=1)
def region_table() -> dict[str, dict[str, Any]]:
    regs = load_regions(str(ROOT / "config" / "regions.yaml"), allow_global=True)
    return {r.id: {"name": r.name.split(" (")[0], "boxes": [[list(p) for p in b] for b in r.boxes]}
            for r in regs if r.id != "global"}


def region_names(ids: list[str]) -> str:
    t = region_table()
    names = [t[i]["name"] if i in t else i for i in ids]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def is_fleet_question(question: str | None) -> bool:
    """True when the question is clearly about an area or a group of ships: it names a region or a
    ship type, or asks about ships in the plural. Topic words alone ("spoofing") are not enough,
    since "Did WATCHDOG show signs of spoofing?" is about one named ship."""
    q = (question or "").lower()
    if not q:
        return False
    s = plan_words(q)
    near_place = bool(s["intents"]) and bool(near_candidates(q))  # "how busy is it near Shingu?"
    return bool(s["regions"] or s["classes"] or _has(q, FLEET_HINTS) or near_place)


def region_matches(q: str) -> list[str]:
    """Regions named in the question. Longer phrases win over the words inside them, so "india west
    coast" is India alone and the bare "west coast" inside it does not also add the US west coast."""
    found: list[tuple[int, int, str]] = []
    for rid, words in REGION_ALIASES.items():
        if rid not in region_table():
            continue
        for w in words:
            for m in re.finditer(r"(?<![a-z])" + re.escape(w), q):
                found.append((m.start(), m.end(), rid))
    taken: list[tuple[int, int]] = []
    regions: list[str] = []
    for start, end, rid in sorted(found, key=lambda f: (f[0] - f[1], f[0])):  # longest first
        if any(start < e and s < end for s, e in taken):
            continue
        taken.append((start, end))
        if rid not in regions:
            regions.append(rid)
    order = list(REGION_ALIASES)
    return sorted(regions, key=order.index)


def plan_words(q: str) -> dict[str, list[str]]:
    regions = region_matches(q)
    for rid, r in region_table().items():  # the configured names work too ("Strait of Hormuz")
        if rid not in regions and r["name"].lower() in q:
            regions.append(rid)
    classes = [c for c, words in CLASS_WORDS.items() if _has(q, words)]
    types = [t for t, words in TYPE_WORDS.items() if _has(q, words)]
    intents = [i for i, words in INTENT_WORDS.items() if _has(q, words)]
    if types and "anomalies" not in intents:
        intents.append("anomalies")
    if not intents and _has(q, COUNT_WORDS):
        intents.append("traffic")
    return {"regions": regions, "classes": classes, "types": types, "intents": intents}


# -- "near <place>" -------------------------------------------------------------------------------
NEAR_NM = 20.0  # default radius around a named place, in nautical miles
MAX_NEAR_KM = 500.0
NEAR_PREP = re.compile(r"(?<![a-z])(near|around|off|outside|close to|next to|by|at|in)\s+(?:the\s+)?"
                       r"(?:(?:port|town|city|coast|harbour|harbor) of\s+)?([^?.!;:]+)")
RADIUS = re.compile(r"within\s+(\d+(?:\.\d+)?)\s*(nm|nautical miles?|km|kilomet(?:er|re)s?|miles?|mi)\b")
WITHIN_OF = re.compile(r"within\s+\d+(?:\.\d+)?\s*(?:nm|nautical miles?|km|kilomet(?:er|re)s?|miles?|mi)\s+of\s+"
                       r"(?:the\s+)?([^?.!;:]+)")
NOT_PLACES = {"the", "a", "an", "last", "past", "this", "that", "these", "those", "next", "my", "our", "their",
              "today", "tonight", "now", "week", "day", "days", "hour", "hours", "minutes", "port", "ports", "area",
              "region", "sea", "ocean", "water", "waters", "general", "total", "all", "any", "each", "every", "which",
              "what", "ship", "ships", "vessel", "vessels", "boat", "boats", "traffic", "risk", "level", "time",
              "real", "terms", "order", "front", "line", "transit", "harbour", "harbor", "coast", "bay"}


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W\d_][\w'\-]*", text)


def near_candidates(q: str) -> list[tuple[str, str | None, bool]]:
    """Possible place names after a word such as "near" or "in", longest first, each with the qualifier
    that follows a comma ("shingu, japan" -> ("shingu", "japan")). The third value marks a place named
    with an explicit radius ("within 10 km of Dover"), which is a circle even if it also names a region."""
    out: list[tuple[str, str | None, bool]] = []
    found = [(m.group(1), True) for m in WITHIN_OF.finditer(q)] + [(m.group(2), False) for m in NEAR_PREP.finditer(q)]
    for text, explicit in found:
        head, _, tail = text.partition(",")
        words = _words(head)[:5]
        qual = " ".join(_words(tail)[:3]) or None
        for n in range(len(words), 0, -1):
            name = " ".join(words[:n])
            if words[0] in NOT_PLACES or any(c[:2] == (name, qual) for c in out):
                continue
            out.append((name, qual, explicit))
    return out


def _is_vocab(name: str) -> bool:
    every = [w for ws in (*REGION_ALIASES.values(), *CLASS_WORDS.values(), *TYPE_WORDS.values(),
                          *INTENT_WORDS.values()) for w in ws]
    names = [r["name"].lower() for r in region_table().values()]
    return any(name == w or name.startswith(w + " ") for w in every) or name in names


def _qual_ok(p: dict[str, Any], qual: str) -> bool:
    q = qual.lower()
    return any(v and (v.lower() == q or v.lower().startswith(q)) for v in (p["country_name"], p["admin1"], p["country"]))


def place_label(p: dict[str, Any]) -> str:
    return ", ".join(x for x in (p["name"], p.get("admin1"), p.get("country_name")) if x)


async def find_place(conn: Conn, q: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str | None]:
    """The named place a question asks about: (place, other places with that name, qualifier)."""
    countries = {r["c"] for r in await rows(conn, "SELECT DISTINCT lower(country_name) AS c FROM places "
                                                  "WHERE country_name IS NOT NULL")}
    for name, qual, explicit in near_candidates(q):
        if name in countries or (_is_vocab(name) and not explicit):
            continue
        cols = "'place' AS source, p.id, p.name, p.country, p.country_name, p.admin1, p.population, p.lat, p.lon"
        found = [dict(r) for r in await rows(conn, f"""
            SELECT {cols} FROM places p WHERE lower(p.ascii) = %s OR lower(p.name) = %s
            ORDER BY p.population DESC, p.id LIMIT 25""", (name, name))]  # noqa: S608
        if not found:  # an alternate name: "San Miguel de Cozumel" is Cozumel
            found = [dict(r) for r in await rows(conn, f"""
                SELECT {cols} FROM place_names n JOIN places p ON p.id = n.place_id WHERE n.name = %s
                ORDER BY p.population DESC, p.id LIMIT 25""", (name,))]  # noqa: S608
        if not found:
            found = [dict(r) for r in await rows(conn, """
                SELECT 'port' AS source, id, name, country, NULL AS country_name, NULL AS admin1, 0 AS population,
                       ST_Y(center::geometry) AS lat, ST_X(center::geometry) AS lon
                FROM ports WHERE lower(name) = %s ORDER BY id LIMIT 5""", (name,))]
        if not found:
            continue
        if qual:
            narrowed = [p for p in found if _qual_ok(p, qual)]
            found = narrowed or found
            qual = qual if narrowed else None
        return found[0], found[1:], qual
    return None, [], None


def near_radius_m(q: str) -> tuple[float, str]:
    m = RADIUS.search(q)
    if not m:
        return NEAR_NM * 1852.0, f"{NEAR_NM:g} nm"
    v, unit = float(m.group(1)), m.group(2)
    metres = v * (1852.0 if unit.startswith("n") else 1000.0 if unit.startswith("k") else 1609.344)
    metres = min(metres, MAX_NEAR_KM * 1000)
    return metres, f"{v:g} {'nm' if unit.startswith('n') else 'km' if unit.startswith('k') else 'miles'}"


def near_sql(near: dict[str, Any] | None, col: str) -> tuple[str, list[Any]]:
    """Rows whose location is within the circle; TRUE when the question names no place."""
    if not near:
        return "TRUE", []
    return (f"ST_DWithin(({col})::geography, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, %s)",
            [near["lon"], near["lat"], near["radius_m"]])


def near_spec(s: dict[str, Any]) -> dict[str, Any]:
    """What a claim records about the circle: the place's table and id (the validator looks the
    coordinates up itself) and the radius."""
    n = s.get("near")
    return {"near": {"source": n["source"], "id": n["id"], "radius_m": n["radius_m"], "radius": n["radius"]}} if n else {}


def _in_regions(lat: float, lon: float) -> list[str]:
    return [rid for rid, r in region_table().items()
            if any(a[0] <= lat <= b[0] and a[1] <= lon <= b[1] for a, b in r["boxes"])]


async def plan(conn: Conn, question: str | None, default_window: str, original: str | None = None) -> Scope:
    """Read a question into a scope. ``original`` is the analyst's own question when ``question`` is a
    planner's rewrite of it: a named place is taken from the analyst's words, since a rewrite can drop
    the qualifier ("Shingu, Wakayama" -> "Shingu") or the place itself."""
    q = (question or "").lower()
    w = plan_words(q)
    named_window = next((name for name, pat in WINDOW_PATTERNS if re.search(pat, q)), None)
    window = named_window or default_window
    s = Scope(regions=w["regions"], classes=w["classes"], anomaly_types=w["types"], intents=w["intents"],
              window=window)
    if "speed" in s.intents:
        s.slowest = _has(q, SLOW_WORDS)
        s.speed_now = named_window is None or bool(re.search(NOW_PATTERN, q))
    no_data = [topic for topic, words in NO_DATA.items() if _has(q, words)]
    if no_data and not s.intents:
        s.unsupported = (f"AquaTrace has no data about {' or '.join(no_data)}. It only knows what ships broadcast "
                         "over AIS (position, speed, course, identity) and what its analytics derive from that.")
        return s
    if no_data:
        s.reading.append(f"AquaTrace has no data about {' or '.join(no_data)}; that part of the question is left out.")
    if not s.intents and not (s.regions or s.classes or _has(q, OVERVIEW_WORDS)):
        s.unsupported = ("The question did not match anything AquaTrace can check, so it was not guessed at. "
                         "Name an area, a type of ship, a ship (MMSI, IMO or name in quotes), or a topic such as "
                         "warnings, risk, speed, traffic or port arrivals.")
        return s
    place, others, qual = await find_place(conn, q) if q else (None, [], None)
    o = (original or "").lower()
    if o and o != q:
        mine = await find_place(conn, o)
        if mine[0] and (place is None or mine[0]["name"].lower() == place["name"].lower()):
            place, others, qual = mine
    if place:
        metres, said = near_radius_m(q)
        s.near = {"source": place["source"], "id": place["id"], "name": place["name"], "label": place_label(place),
                  "lat": float(place["lat"]), "lon": float(place["lon"]), "radius_m": metres, "radius": said}
        s.regions = []  # the circle is the area; the wider region named alongside it ("Japan") is not
    if "ports" in s.intents and q:
        # A port named in the question, matched on whole words, longest names first.
        names = await rows(conn, "SELECT id, name, country FROM ports WHERE length(name) >= 4")
        hits = [dict(p) for p in names if re.search(r"(?<![a-z])" + re.escape(p["name"].lower()) + r"(?![a-z])", q)]
        s.ports = sorted(hits, key=lambda p: -len(p["name"]))[:3]
    if not s.intents:
        s.intents = ["traffic", "anomalies", "risk"]
        s.reading.append("No specific topic was recognised, so this is an overview of traffic, warnings and risk.")
    if s.near:
        n = s.near
        s.reading.append(f"Area: within {n['radius']} of {n['label']} ({n['lat']:.2f}, {n['lon']:.2f}).")
        if others:
            alt = "; ".join(f"{place_label(o)} ({o['lat']:.2f}, {o['lon']:.2f})" for o in others[:3])
            s.reading.append(f"{len(others) + 1} places have this name{' in ' + qual.title() if qual else ''}; used "
                             f"the largest. Others: {alt}. Add the province or country after a comma to pick one.")
        if not _in_regions(n["lat"], n["lon"]):
            s.reading.append("This place is outside every region AquaTrace receives AIS data for, so it has no "
                             "ships to count there.")
    elif s.regions:
        s.reading.append(f"Area: {region_names(s.regions)}.")
    else:
        s.reading.append("Area: all monitored regions.")
    if s.classes:
        s.reading.append("Ships: " + ", ".join(CLASS_LABEL[c] for c in s.classes) + ".")
    if s.anomaly_types:
        s.reading.append("Warnings about: " + ", ".join(t.replace("_", " ") for t in s.anomaly_types) + ".")
    if s.ports:
        s.reading.append("Port: " + ", ".join(p["name"] for p in s.ports) + ".")
    if "speed" in s.intents:
        s.reading.append("Speed: " + ("slowest moving ships" if s.slowest else "fastest ships") + ", "
                         + ("latest reports (last 15 minutes)." if s.speed_now else f"over {window}."))
    if window != default_window:
        s.reading.append(f"Time: {window}, taken from the question.")
    return s


# -- shared filters (the validator builds its own copies) ---------------------------------------
def _boxes_sql(regions: list[str], col: str) -> tuple[str, list[Any]]:
    t = region_table()
    parts, params = [], []
    for rid in regions:
        for (lat0, lon0), (lat1, lon1) in t.get(rid, {}).get("boxes", []):
            parts.append(f"ST_Intersects({col}, ST_MakeEnvelope(%s, %s, %s, %s, 4326))")
            params += [lon0, lat0, lon1, lat1]
    return ("(" + " OR ".join(parts) + ")" if parts else "FALSE"), params


CLASS_ONE = {"tanker": "tanker", "cargo": "cargo ship", "passenger": "passenger ship", "fishing": "fishing boat",
             "tug": "tug", "pleasure": "pleasure craft", "military": "military vessel",
             "sar": "search-and-rescue vessel", "other": "other vessel"}


def scope_desc(s: dict[str, Any], one: bool = False) -> str:
    labels = CLASS_ONE if one else CLASS_LABEL
    who = " or ".join(labels[c] for c in s.get("classes") or []) or ("vessel" if one else "vessels")
    if s.get("near"):
        return f"{who} within {s['near']['radius']} of {s['near']['label']}"
    where = region_names(s["regions"]) if s.get("regions") else "all monitored regions"
    return f"{who} in {where}"


# -- tools --------------------------------------------------------------------------------------
def live_tolerance(spec: dict[str, Any]) -> int:
    """How far a re-count may differ from a claimed count. Counts that filter on a ship's current type,
    or place findings and ratings by the ship's current location, can move by a few while live static
    reports keep updating vessels between counting and re-counting: they allow 0.5% (rounded up).
    Everything else, and every claimed zero, must match exactly. The validator derives this from the
    claim's own filters; it never takes a tolerance from the claim."""
    live = bool(spec.get("classes")) or (
        spec.get("type") in ("fleet_anomaly_count", "fleet_risk_count") and bool(spec.get("regions")))
    expected = int(spec.get("expected") or 0)
    return -(-expected * 5 // 1000) if live and expected > 0 else 0


async def count_vessels(conn: Conn, regions: list[str], classes: list[str], start: datetime, end: datetime,
                        near: dict[str, Any] | None = None) -> int:
    nsql, nparams = near_sql(near, "vp.geom")
    r = await rows(conn, f"""
        SELECT count(DISTINCT vp.mmsi) AS n FROM vessel_positions vp
        LEFT JOIN vessels v ON v.mmsi = vp.mmsi
        WHERE vp.event_time >= %s AND vp.event_time < %s AND vp.received_at < %s
          AND (cardinality(%s::text[]) = 0 OR vp.region = ANY(%s))
          AND (cardinality(%s::text[]) = 0 OR v.vessel_class = ANY(%s)) AND {nsql}""",  # noqa: S608
                   (start, end, end, regions, regions, classes, classes, *nparams))
    return int(r[0]["n"])


async def traffic(conn: Conn, s: dict[str, Any], start: datetime, end: datetime,
                  breakdown: bool = True) -> list[Draft]:
    src = {"agent": "fleet", "tool": "traffic"}
    base = {"type": "fleet_vessel_count", "start": start.isoformat(), "end": end.isoformat()}
    regions, classes = s["regions"], s["classes"]
    base.update(near_spec(s))
    n = await count_vessels(conn, regions, classes, start, end, s.get("near"))
    nsql, nparams = near_sql(s.get("near"), "vp.geom")
    out = [draft("count", f"{n} distinct {scope_desc(s)} reported a position in the window.", n,
                 {**base, "regions": regions, "classes": classes, "expected": n},
                 src, "traffic")]
    if not breakdown:
        return out
    if not classes and n:
        by = await rows(conn, f"""
            SELECT v.vessel_class AS c, count(DISTINCT vp.mmsi) AS n FROM vessel_positions vp
            JOIN vessels v ON v.mmsi = vp.mmsi
            WHERE vp.event_time >= %s AND vp.event_time < %s AND vp.received_at < %s AND v.vessel_class IS NOT NULL
              AND (cardinality(%s::text[]) = 0 OR vp.region = ANY(%s)) AND {nsql}
            GROUP BY 1 ORDER BY 2 DESC LIMIT 6""", (start, end, end, regions, regions, *nparams))  # noqa: S608
        for r in by:
            out.append(draft("count", f"{r['n']} of them were {CLASS_LABEL.get(r['c'], r['c'])}.", r["n"],
                             {**base, "regions": regions, "classes": [r["c"]], "expected": r["n"]}, src, "traffic"))
    if not regions and not s.get("near") and n:
        by = await rows(conn, """
            SELECT vp.region AS r, count(DISTINCT vp.mmsi) AS n FROM vessel_positions vp
            LEFT JOIN vessels v ON v.mmsi = vp.mmsi
            WHERE vp.event_time >= %s AND vp.event_time < %s AND vp.received_at < %s AND vp.region IS NOT NULL
              AND (cardinality(%s::text[]) = 0 OR v.vessel_class = ANY(%s))
            GROUP BY 1 ORDER BY 2 DESC LIMIT 8""", (start, end, end, classes, classes))
        for r in by:
            if r["r"] not in region_table():
                continue
            out.append(draft("count", f"{r['n']} {scope_desc({**s, 'regions': [r['r']]})}.", r["n"],
                             {**base, "regions": [r["r"]], "classes": classes, "expected": r["n"]}, src, "traffic"))
    return out


ANOMALY_SCOPE = """
    FROM anomalies a
    LEFT JOIN vessels v ON v.mmsi = a.mmsi
    LEFT JOIN vessel_latest vl ON vl.mmsi = a.mmsi
    WHERE a.window_end >= %s AND a.window_start < %s AND a.detected_at < %s
      AND (cardinality(%s::text[]) = 0 OR a.type = ANY(%s))
      AND (cardinality(%s::text[]) = 0 OR v.vessel_class = ANY(%s))
      AND (cardinality(%s::text[]) = 0 OR {region}) AND {near}"""


def anomaly_region_sql(regions: list[str]) -> tuple[str, list[Any]]:
    """A finding is in a region if its location is in a region box; findings without a location
    (identity changes) use the vessel's current region."""
    box, params = _boxes_sql(regions, "a.geom")
    return f"(CASE WHEN a.geom IS NOT NULL THEN {box} ELSE vl.region = ANY(%s) END)", [*params, regions]


async def anomalies(conn: Conn, s: dict[str, Any], start: datetime, end: datetime) -> tuple[list[Draft], list[dict[str, Any]]]:
    src = {"agent": "fleet", "tool": "anomalies"}
    regions, classes, types = s["regions"], s["classes"], s["anomaly_types"]
    region, rparams = anomaly_region_sql(regions)
    nsql, nparams = near_sql(s.get("near"), "COALESCE(a.geom, vl.geom::geography)")
    where = ANOMALY_SCOPE.format(region=region, near=nsql)
    params = [start, end, end, types, types, classes, classes, regions, *rparams, *nparams]
    base = {"type": "fleet_anomaly_count", "regions": regions, "classes": classes, "start": start.isoformat(),
            "end": end.isoformat(), **near_spec(s)}
    total = await rows(conn, f"SELECT count(*) AS n, count(DISTINCT a.mmsi) AS v {where}", params)  # noqa: S608
    n, nv = int(total[0]["n"]), int(total[0]["v"])
    what = ", ".join(t.replace("_", " ") for t in types) + " warnings" if types else "warnings"
    out = [draft("count", f"{n} {what} were raised for {scope_desc(s)} in the window.", n,
                 {**base, "anomaly_types": types, "expected": n}, src, "anomalies"),
           draft("count", f"They involve {nv} distinct vessels.", nv,
                 {**base, "anomaly_types": types, "distinct_vessels": True, "expected": nv},
                 src, "anomalies")]
    if n and len(types) != 1:
        by = await rows(conn, f"SELECT a.type AS t, count(*) AS n {where} GROUP BY 1 ORDER BY 2 DESC LIMIT 6",  # noqa: S608
                        params)
        for r in by:
            out.append(draft("count", f"{r['n']} were {r['t'].replace('_', ' ')} warnings.", r["n"],
                             {**base, "anomaly_types": [r["t"]], "expected": r["n"]},
                             src, "anomalies"))
    top = await rows(conn, f"""
        SELECT a.id, a.mmsi, a.type, a.severity, a.score, a.status, a.method, a.evidence, a.window_start,
               a.window_end, v.name {where}
        ORDER BY CASE a.severity WHEN 'critical' THEN 5 WHEN 'high' THEN 4 WHEN 'medium' THEN 3
                                 WHEN 'low' THEN 2 ELSE 1 END DESC, a.score DESC NULLS LAST, a.window_end DESC
        LIMIT 8""", params)  # noqa: S608
    for a in top:
        who = f"{a['name'] or 'unnamed vessel'} (MMSI {a['mmsi']})"
        summary = a["evidence"].get("summary", a["type"])
        out.append(draft("anomaly", f"Anomaly #{a['id']}, {who}: {a['type']}, {a['severity']}, {a['status']}. {summary}",
                         {"id": a["id"], "type": a["type"], "severity": a["severity"], "status": a["status"],
                          "mmsi": a["mmsi"], "name": a["name"], "detail": evidence_detail(a["evidence"]),
                          "score": None if a["score"] is None else float(a["score"]), "summary": summary},
                         {"type": "anomaly", "id": a["id"], "mmsi": a["mmsi"], "anomaly_type": a["type"],
                          "severity": a["severity"], "name": a["name"]},
                         {**src, "method": a["method"]}, "anomalies", [f"anomaly:{a['id']}"]))
    facts = [{"id": a["id"], "method": a["method"], "evidence": a["evidence"]} for a in top]
    return out, facts


RISK_LATEST = """
    WITH latest AS (
        SELECT DISTINCT ON (mmsi) mmsi, computed_at, risk_score, level FROM risk_history
        WHERE computed_at <= %s AND computed_at > %s - interval '{lookback}'
        ORDER BY mmsi, computed_at DESC)
    SELECT {cols} FROM latest l
    LEFT JOIN vessels v ON v.mmsi = l.mmsi
    LEFT JOIN vessel_latest vl ON vl.mmsi = l.mmsi
    WHERE (cardinality(%s::text[]) = 0 OR vl.region = ANY(%s))
      AND (cardinality(%s::text[]) = 0 OR v.vessel_class = ANY(%s)) AND {near} {extra}"""


async def risk(conn: Conn, s: dict[str, Any], end: datetime) -> list[Draft]:
    src = {"agent": "fleet", "tool": "risk"}
    regions, classes = s["regions"], s["classes"]
    nsql, nparams = near_sql(s.get("near"), "vl.geom")
    params = [end, end, regions, regions, classes, classes, *nparams]
    sql = RISK_LATEST.format(lookback=RISK_LOOKBACK, cols="l.level AS level, count(*) AS n", extra="GROUP BY 1",
                             near=nsql)
    levels = {r["level"]: int(r["n"]) for r in await rows(conn, sql, params)}
    rated = sum(levels.values())
    base = {"type": "fleet_risk_count", "regions": regions, "classes": classes, "end": end.isoformat(),
            "lookback": RISK_LOOKBACK, **near_spec(s)}
    out = [draft("count", f"{rated} {scope_desc(s)} had a risk rating computed in the {RISK_LOOKBACK} before the "
                          "end of the window.", rated, {**base, "level": None, "expected": rated},
                 src, "risk")]
    for level in ("CRITICAL", "WARNING"):
        k = levels.get(level, 0)
        out.append(draft("count", f"{k} of them were rated {level}.", k,
                         {**base, "level": level, "expected": k}, src, "risk"))
    sql = RISK_LATEST.format(lookback=RISK_LOOKBACK, cols="l.mmsi, l.computed_at, l.risk_score, l.level, v.name",
                             extra="ORDER BY l.risk_score DESC, l.mmsi LIMIT 8", near=nsql)
    for r in await rows(conn, sql, params):
        score = round(float(r["risk_score"]), 4)
        who = f"{r['name'] or 'unnamed vessel'} (MMSI {r['mmsi']})"
        out.append(draft("risk", f"{who}: risk score {score} ({r['level']}) computed {fmt_t(r['computed_at'])}.",
                         {"score": score, "level": r["level"], "mmsi": r["mmsi"], "name": r["name"]},
                         {"type": "risk", "mmsi": r["mmsi"], "computed_at": r["computed_at"].isoformat(),
                          "score": score, "level": r["level"], "name": r["name"]}, src, "risk"))
    return out


PORT_SCOPE = """
    FROM port_calls pc JOIN ports p ON p.id = pc.port_id LEFT JOIN vessels v ON v.mmsi = pc.mmsi
    WHERE pc.arrival >= %s AND pc.arrival < %s
      AND (cardinality(%s::int[]) = 0 OR pc.port_id = ANY(%s))
      AND (cardinality(%s::text[]) = 0 OR v.vessel_class = ANY(%s))
      AND (cardinality(%s::text[]) = 0 OR {region}) AND {near}"""


def port_region_sql(regions: list[str]) -> tuple[str, list[Any]]:
    return _boxes_sql(regions, "p.center")


async def ports(conn: Conn, s: dict[str, Any], start: datetime, end: datetime) -> list[Draft]:
    src = {"agent": "fleet", "tool": "port_calls"}
    regions, classes = s["regions"], s["classes"]
    port_ids = [p["id"] for p in s.get("ports") or []]
    region, rparams = port_region_sql(regions)
    nsql, nparams = near_sql(s.get("near"), "p.center")
    where = PORT_SCOPE.format(region=region, near=nsql)
    params = [start, end, port_ids, port_ids, classes, classes, regions, *rparams, *nparams]
    base = {"type": "fleet_port_call_count", "regions": regions, "classes": classes, "start": start.isoformat(),
            "end": end.isoformat(), **near_spec(s)}
    n = int((await rows(conn, f"SELECT count(*) AS n {where}", params))[0]["n"])  # noqa: S608
    at = ", ".join(p["name"] for p in s.get("ports") or []) or None
    out = [draft("count", f"{n} port arrivals by {scope_desc(s)}{' at ' + at if at else ''} in the window.", n,
                 {**base, "port_ids": port_ids, "expected": n}, src, "ports")]
    if n and len(port_ids) != 1:
        busiest = await rows(conn, f"SELECT p.id, p.name, count(*) AS n {where} GROUP BY 1, 2 ORDER BY 3 DESC, 2 LIMIT 5",  # noqa: S608
                             params)
        for r in busiest:
            out.append(draft("count", f"{r['n']} of them were at {r['name']}.", r["n"],
                             {**base, "port_ids": [r["id"]], "port_name": r["name"], "expected": r["n"]}, src, "ports"))
    recent = await rows(conn, f"""SELECT pc.id, pc.mmsi, pc.port_id, pc.arrival, p.name AS port, v.name
                                  {where} ORDER BY pc.arrival DESC LIMIT 6""", params)  # noqa: S608
    for r in recent:
        who = f"{r['name'] or 'unnamed vessel'} (MMSI {r['mmsi']})"
        out.append(draft("port_call", f"{who} arrived at {r['port']} at {fmt_t(r['arrival'])}.",
                         {"port": r["port"], "arrival": fmt_t(r["arrival"]), "mmsi": r["mmsi"], "name": r["name"]},
                         {"type": "port_call", "id": r["id"], "mmsi": r["mmsi"], "port_id": r["port_id"],
                          "arrival": r["arrival"].isoformat(), "name": r["name"], "port_name": r["port"]},
                         src, "ports"))
    return out


MAX_PLAUSIBLE_KN = 50.0  # AIS speeds above this are almost always faulty reports
NOW_SPAN = timedelta(minutes=15)
SPEED_SCOPE = """
    FROM vessel_positions vp LEFT JOIN vessels v ON v.mmsi = vp.mmsi
    WHERE vp.event_time >= %s AND vp.event_time < %s AND vp.received_at < %s
      AND vp.sog_knots IS NOT NULL AND vp.sog_knots <= %s AND NOT vp.suspect_jump AND vp.sog_knots >= %s
      AND (cardinality(%s::text[]) = 0 OR vp.region = ANY(%s))
      AND (cardinality(%s::text[]) = 0 OR v.vessel_class = ANY(%s)) AND {near}"""


def speed_window(s: dict[str, Any], start: datetime, end: datetime) -> datetime:
    return end - NOW_SPAN if s.get("speed_now") else start


async def speed(conn: Conn, s: dict[str, Any], start: datetime, end: datetime) -> list[Draft]:
    """Fastest (or slowest moving) ships by reported speed over ground. The ranking itself is a claim:
    "no ship in scope reported more than X knots", re-counted by the validator."""
    src = {"agent": "fleet", "tool": "speed", "method": f"AIS speed over ground; reports above "
                                                        f"{MAX_PLAUSIBLE_KN:g} kn or flagged as jumps are excluded"}
    regions, classes = s["regions"], s["classes"]
    t0 = speed_window(s, start, end)
    floor = 1.0 if s.get("slowest") else 0.0  # "slowest" means slowest of the ships under way
    nsql, nparams = near_sql(s.get("near"), "vp.geom")
    scope = SPEED_SCOPE.format(near=nsql)
    params = [t0, end, end, MAX_PLAUSIBLE_KN, floor, regions, regions, classes, classes, *nparams]
    base = {"type": "fleet_speed", "regions": regions, "classes": classes, "start": t0.isoformat(),
            "end": end.isoformat(), "max_knots": MAX_PLAUSIBLE_KN, "min_knots": floor, **near_spec(s)}
    n = int((await rows(conn, f"SELECT count(DISTINCT vp.mmsi) AS n {scope}", params))[0]["n"])  # noqa: S608
    moving = "moving " if s.get("slowest") else ""
    out = [draft("count", f"{n} {moving}{scope_desc(s)} reported a usable speed in the window.", n,
                 {**base, "mode": "vessels", "expected": n}, src, "speed")]
    if not n:
        return out
    order = "ASC" if s.get("slowest") else "DESC"
    top = await rows(conn, f"""
        SELECT * FROM (SELECT DISTINCT ON (vp.mmsi) vp.mmsi, vp.event_time, vp.sog_knots, v.name, v.vessel_class
                       {scope} ORDER BY vp.mmsi, vp.sog_knots {order}, vp.event_time DESC) x
        ORDER BY x.sog_knots {order}, x.mmsi LIMIT 8""", params)  # noqa: S608
    edge = float(top[0]["sog_knots"])
    word = "below" if s.get("slowest") else "above"
    out.append(draft("count", f"No {moving}{scope_desc(s, True)} reported a speed {word} {edge:g} knots in the window.",
                     0, {**base, "mode": word, "threshold": edge, "expected": 0}, src, "speed"))
    for r in top:
        sog = float(r["sog_knots"])
        who = f"{r['name'] or 'unnamed vessel'} (MMSI {r['mmsi']})"
        out.append(draft("position", f"{who} reported {sog:g} knots at {fmt_t(r['event_time'])}.",
                         {"mmsi": r["mmsi"], "name": r["name"], "knots": sog, "t": fmt_t(r["event_time"]),
                          "vessel_class": r["vessel_class"]},
                         {"type": "speed_fix", "mmsi": r["mmsi"], "t": r["event_time"].isoformat(), "knots": sog,
                          "name": r["name"]}, src, "speed"))
    return out


async def assess(conn: Conn, s: dict[str, Any], start: datetime, end: datetime) -> dict[str, Any]:
    claims: list[Draft] = []
    facts: dict[str, Any] = {"analytics": {"anomalies": []}}
    if "traffic" in s["intents"]:
        claims += await traffic(conn, s, start, end)
    elif "anomalies" in s["intents"]:  # how many ships were looked at, so "none found" means something
        claims += await traffic(conn, s, start, end, breakdown=False)
    if "anomalies" in s["intents"]:
        c, f = await anomalies(conn, s, start, end)
        claims += c
        facts["analytics"]["anomalies"] = f
    if "risk" in s["intents"]:
        claims += await risk(conn, s, end)
    if "ports" in s["intents"]:
        claims += await ports(conn, s, start, end)
    if "speed" in s["intents"]:
        claims += await speed(conn, s, start, end)
    return {"claims": claims, "facts": facts}


# -- plain-language answer ------------------------------------------------------------------------
def fleet_plain(claims: list[dict[str, Any]], scope: dict[str, Any], window: str) -> dict[str, Any]:
    """Short, cited statements for a fleet answer, built only from the verified claims."""
    from investigation.plain import (
        GLOSSARY,
        SEVERITY_WORDS,
        STATUS_WORDS,
        TYPE_NAMES,
        WINDOW_WORDS,
        _anomaly_sentence,
    )

    when = WINDOW_WORDS.get(window, window)
    by_tool: dict[str, list[dict[str, Any]]] = {}
    for c in claims:
        by_tool.setdefault(c["source"].get("tool", ""), []).append(c)
    points: list[dict[str, Any]] = [{"group": "context", "tone": "info", "label": "How the question was read",
                                     "text": " ".join(scope.get("reading") or []), "claim_ids": []}]
    head: list[str] = []
    head_ids: list[str] = []
    terms = {"MMSI"}

    t = by_tool.get("traffic", [])
    seen = None
    if t:
        total, parts = t[0], t[1:]
        seen = total["value"]
        if seen:
            head.append(f"{seen:,} {scope_desc(scope, seen == 1)} {'was' if seen == 1 else 'were'} active in {when}.")
        else:
            head.append(f"No {scope_desc(scope)} reported a position in {when}, so there was nothing to check. "
                        "Receiver coverage there may be limited.")
        head_ids.append(total["id"])
        if parts:
            points.append({"group": "context", "tone": "info", "label": "Traffic breakdown",
                           "text": " ".join(c["text"] for c in parts), "claim_ids": [c["id"] for c in parts]})

    a = by_tool.get("anomalies", [])
    if a:
        counts = [c for c in a if c["kind"] == "count"]
        listed = [c for c in a if c["kind"] == "anomaly"]
        n, nv = counts[0]["value"], counts[1]["value"]
        types = scope.get("anomaly_types") or []
        names = [TYPE_NAMES.get(t, (t.replace("_", " "), t.replace("_", " ") + " warnings"))[1] for t in types]
        what = (", ".join(names[:-1]) + " or " + names[-1]) if len(names) > 1 else (names[0] if names else "warnings")
        if n:
            if len(types) == 1:
                noun = TYPE_NAMES.get(types[0], (types[0].replace("_", " ") + " warning",))[0] if n == 1 else what
            else:
                noun = "warning" if n == 1 else "warnings"
            head.append(f"{n:,} {noun} {'were' if n != 1 else 'was'} recorded, "
                        f"involving {nv:,} ship{'s' if nv != 1 else ''}.")
        elif seen != 0:  # with no ships seen, the traffic sentence already says there was nothing to check
            head.append(f"No {what} were recorded for {scope_desc(scope)} in {when}.")
        head_ids += [counts[0]["id"], counts[1]["id"]]
        if len(counts) > 2:
            by_type = "; ".join(
                f"{c['value']:,} {TYPE_NAMES.get(c['verify']['anomaly_types'][0], ('', c['verify']['anomaly_types'][0].replace('_', ' ') + ' warnings'))[1]}"
                for c in counts[2:])
            points.append({"group": "warnings", "tone": "alert", "label": "Warnings by type",
                           "text": by_type[0].upper() + by_type[1:] + ".", "claim_ids": [c["id"] for c in counts[2:]]})
        for c in listed:
            v = c["value"]
            single = TYPE_NAMES.get(v["type"], (v["type"].replace("_", " "),))[0]
            who = v.get("name") or f"MMSI {v['mmsi']}"
            label = f"{who}: {single} ({SEVERITY_WORDS.get(v['severity'], v['severity'])}, " \
                    f"{STATUS_WORDS.get(v.get('status', ''), v.get('status') or 'status unknown')})"
            points.append({"group": "warnings", "tone": "alert", "label": label,
                           "text": _anomaly_sentence(who, v.get("detail") or {}, v["type"]), "claim_ids": [c["id"]]})

    r = by_tool.get("risk", [])
    if r:
        counts = [c for c in r if c["kind"] == "count"]
        listed = [c for c in r if c["kind"] == "risk"]
        crit, warn = counts[1]["value"], counts[2]["value"]
        head.append(f"Of {counts[0]['value']:,} rated {scope_desc(scope)}, {crit:,} {'is' if crit == 1 else 'are'} "
                    f"rated critical and {warn:,} warning on the risk scale.")
        head_ids += [c["id"] for c in counts]
        terms.add("risk rating")
        if listed:
            text = "; ".join(f"{c['value'].get('name') or 'MMSI ' + str(c['value']['mmsi'])} "
                             f"({str(c['value']['level']).lower()}, {float(c['value']['score']):.2f})" for c in listed)
            points.append({"group": "warnings" if crit or warn else "context", "tone": "alert" if crit else "info",
                           "label": "Highest risk ratings", "text": text + ".", "claim_ids": [c["id"] for c in listed]})

    p = by_tool.get("port_calls", [])
    if p:
        counts = [c for c in p if c["kind"] == "count"]
        listed = [c for c in p if c["kind"] == "port_call"]
        n = counts[0]["value"]
        at = " at " + ", ".join(x["name"] for x in scope.get("ports") or []) if scope.get("ports") else ""
        head.append(f"{n:,} port arrival{'s' if n != 1 else ''}{at} by {scope_desc(scope, n == 1)} in {when}.")
        head_ids.append(counts[0]["id"])
        if len(counts) > 1:
            points.append({"group": "context", "tone": "info", "label": "Busiest ports",
                           "text": " ".join(c["text"] for c in counts[1:]), "claim_ids": [c["id"] for c in counts[1:]]})
        if listed:
            points.append({"group": "context", "tone": "info", "label": "Latest arrivals",
                           "text": " ".join(c["text"] for c in listed), "claim_ids": [c["id"] for c in listed]})

    sp = by_tool.get("speed", [])
    if sp:
        n = sp[0]["value"]
        listed = [c for c in sp if c["kind"] == "position"]
        span = "in the last 15 minutes" if scope.get("speed_now") else f"in {when}"
        if not listed:
            head.append(f"No {scope_desc(scope)} reported a usable speed {span}. Receiver coverage there may be "
                        "limited.")
            head_ids.append(sp[0]["id"])
        else:
            first = listed[0]["value"]
            who = first.get("name") or f"MMSI {first['mmsi']}"
            kind = "slowest moving" if scope.get("slowest") else "fastest"
            kn = first["knots"]
            head.append(f"The {kind} of {n:,} {scope_desc(scope, n == 1)} reporting {span} was {who} at "
                        f"{kn:g} knot{'' if kn == 1 else 's'} ({kn * 1.852:.0f} km/h).")
            head_ids += [sp[0]["id"], sp[1]["id"], listed[0]["id"]]
            points.append({"group": "context", "tone": "info",
                           "label": "Slowest moving ships" if scope.get("slowest") else "Fastest ships",
                           "text": "; ".join(f"{c['value'].get('name') or 'MMSI ' + str(c['value']['mmsi'])} "
                                             f"{c['value']['knots']:g} kn" for c in listed) + ".",
                           "claim_ids": [c["id"] for c in listed]})
            points.append({"group": "context", "tone": "info", "label": "About these speeds",
                           "text": "Speeds are what each ship reports over AIS (speed over ground). Reports above "
                                   f"{MAX_PLAUSIBLE_KN:g} knots and positions flagged as impossible jumps are set "
                                   "aside as faulty." + (" Ships slower than 1 knot count as stopped." if
                                                         scope.get("slowest") else ""),
                           "claim_ids": [sp[1]["id"]]})
        terms.add("knots")

    block = {"mmsi": 0, "name": scope_desc(scope), "headline": " ".join(head) or "Nothing matched the question.",
             "headline_claim_ids": head_ids, "points": points}
    return {"vessels": [], "fleet": block, "glossary": [{"term": k, "meaning": GLOSSARY[k]} for k in GLOSSARY if k in terms],
            "method": "Plain-language rewrite of the verified claims by fixed templates; numbers are the claims' own "
                      "values. Counts that depend on a ship's current type or location may drift by up to 0.5% "
                      "while live data arrives; the validator re-counts them and records the difference."}


def unanswered_report(question: str | None, scope: dict[str, Any]) -> dict[str, Any]:
    """What the user sees when a question cannot be answered from grounded data: the reason, how the
    question was read, what can be asked instead. Contains no facts, so there is nothing to validate."""
    return {"kind": "unanswered", "title": "This question can't be answered from AquaTrace's data",
            "question": question, "reason": scope["unsupported"], "reading": scope.get("reading") or [],
            "can_answer": CAPABILITIES, "suggestions": SUGGESTIONS}
