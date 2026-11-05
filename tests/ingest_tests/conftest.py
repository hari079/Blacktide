from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "aisstream_sample.jsonl"


@pytest.fixture(scope="session")
def recorded_messages() -> list[dict[str, Any]]:
    """Real AISStream traffic recorded 2026-11-04 (English Channel + Singapore)."""
    return [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines() if line]


def make_position_msg(
    mmsi: int = 232013572,
    lat: float = 50.86,
    lon: float = -1.31,
    time_utc: str = "2026-11-04 18:05:48.368140535 +0000 UTC",
    msg_type: str = "PositionReport",
    **fields: Any,
) -> dict[str, Any]:
    body = {"UserID": mmsi, "Latitude": lat, "Longitude": lon, "Sog": 10.0, "Cog": 90.0,
            "TrueHeading": 90, "RateOfTurn": 0, "NavigationalStatus": 0, "Timestamp": 48}
    body.update(fields)
    return {
        "MessageType": msg_type,
        "MetaData": {"MMSI": mmsi, "ShipName": "TEST", "latitude": lat, "longitude": lon,
                     "time_utc": time_utc},
        "Message": {msg_type: body},
    }


RECEIVED = datetime(2026, 11, 4, 18, 5, 49, tzinfo=UTC)
NOW = datetime(2026, 11, 4, 18, 6, 0, tzinfo=UTC)
