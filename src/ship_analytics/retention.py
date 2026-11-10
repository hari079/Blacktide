"""Apply the raw-position retention policy; idempotent, run by the migrate service on every start.

    python -m ship_analytics.retention

``POSITION_RETENTION_DAYS`` (default 90) is how long raw ``vessel_positions`` chunks are kept;
0 keeps everything. Timescale drops whole day-chunks once they are older than that. The
hourly and per-minute traffic-density aggregates keep their history: their refresh windows
(3 days and 2 hours) never reach back to dropped chunks.
"""

from __future__ import annotations

import os

import psycopg

from ingest.config import get_ingest_settings

DEFAULT_DAYS = 90


def retention_days() -> int:
    raw = os.environ.get("POSITION_RETENTION_DAYS", "").strip()
    days = int(raw) if raw else DEFAULT_DAYS
    if days < 0 or 0 < days < 8:
        # Compression starts at 7 days; keep at least a day of compressed history beyond it.
        raise SystemExit(f"POSITION_RETENTION_DAYS must be 0 (keep all) or at least 8, got {days}")
    return days


def apply(conn: psycopg.Connection, days: int) -> str:
    conn.execute("SELECT remove_retention_policy('vessel_positions', if_exists => true)")
    if days == 0:
        return "vessel_positions: no retention, raw positions are kept forever"
    conn.execute(f"SELECT add_retention_policy('vessel_positions', drop_after => interval '{days} days')")
    return f"vessel_positions: raw positions older than {days} days are dropped daily"


def main() -> None:
    days = retention_days()
    url = get_ingest_settings().database_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as conn:
        print(apply(conn, days), flush=True)


if __name__ == "__main__":
    main()
