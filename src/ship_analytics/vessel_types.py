"""Normalize AIS ship-type metadata. Unknown types stay unknown (``None``)."""

from __future__ import annotations

_KNOWN_TYPES = {"Cargo", "Tanker", "Passenger", "Fishing", "Military", "Pleasure", "Tug"}


def normalize_vessel_type(value: object | None, mmsi: int) -> str | None:
    """Return an AIS type when present, otherwise ``None``.

    AIS position reports usually omit ship type; it arrives later via static
    messages. A missing type is reported as unknown, never guessed. ``mmsi`` is
    kept in the signature for caller compatibility.
    """
    raw = str(value or "").strip()
    if raw in _KNOWN_TYPES:
        return raw
    lowered = raw.lower()
    for name in _KNOWN_TYPES:
        if name.lower() in lowered:
            return name
    if raw.isdigit():
        code = int(raw)
        if 70 <= code <= 79 or 80 <= code <= 89:
            return "Cargo" if code < 80 else "Tanker"
        if 60 <= code <= 69:
            return "Passenger"
        if 30 <= code <= 39:
            return "Fishing"
        if 50 <= code <= 59:
            return "Tug"
    return None
