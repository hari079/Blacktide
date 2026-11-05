"""Decode AIS ship-type codes (ITU-R M.1371 table 53) and navigational status.

Unknown / "not available" codes decode to ``None`` (never a guessed class).
"""

from __future__ import annotations

VesselClass = str  # cargo|tanker|passenger|fishing|tug|military|pleasure|sar|other

NAV_STATUS: dict[int, str] = {
    0: "Under way using engine",
    1: "At anchor",
    2: "Not under command",
    3: "Restricted manoeuvrability",
    4: "Constrained by her draught",
    5: "Moored",
    6: "Aground",
    7: "Engaged in fishing",
    8: "Under way sailing",
    9: "Reserved (HSC)",
    10: "Reserved (WIG)",
    11: "Power-driven vessel towing astern",
    12: "Power-driven vessel pushing ahead or towing alongside",
    13: "Reserved",
    14: "AIS-SART / MOB / EPIRB active",
    15: "Not defined",
}

_SPECIAL: dict[int, tuple[str, VesselClass]] = {
    30: ("Fishing", "fishing"),
    31: ("Towing", "tug"),
    32: ("Towing (length > 200 m or breadth > 25 m)", "tug"),
    33: ("Dredging or underwater operations", "other"),
    34: ("Diving operations", "other"),
    35: ("Military operations", "military"),
    36: ("Sailing", "pleasure"),
    37: ("Pleasure craft", "pleasure"),
    50: ("Pilot vessel", "other"),
    51: ("Search and rescue vessel", "sar"),
    52: ("Tug", "tug"),
    53: ("Port tender", "other"),
    54: ("Anti-pollution equipment", "other"),
    55: ("Law enforcement", "military"),
    58: ("Medical transport", "other"),
    59: ("Noncombatant ship (RR Resolution No. 18)", "other"),
}

_HAZ = {1: "hazardous category A", 2: "hazardous category B", 3: "hazardous category C",
        4: "hazardous category D"}

_FAMILIES: dict[int, tuple[str, VesselClass]] = {
    2: ("Wing in ground", "other"),
    4: ("High-speed craft", "passenger"),
    6: ("Passenger", "passenger"),
    7: ("Cargo", "cargo"),
    8: ("Tanker", "tanker"),
    9: ("Other type", "other"),
}


def decode_ship_type(code: int | None) -> tuple[str | None, VesselClass | None]:
    """Return ``(label, vessel_class)`` for an AIS ship type code."""
    if code is None or code <= 0 or code > 99:
        return None, None
    if code in _SPECIAL:
        return _SPECIAL[code]
    family, digit = divmod(code, 10)
    if family in _FAMILIES:
        label, cls = _FAMILIES[family]
        if digit in _HAZ:
            label = f"{label}, {_HAZ[digit]}"
        return label, cls
    if 1 <= code <= 19:
        return "Reserved", None
    return "Reserved for future use", None


def decode_nav_status(code: int | None) -> str | None:
    if code is None:
        return None
    return NAV_STATUS.get(code)
