"""Raw-position retention policy (``ship_analytics.retention``)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest

from ship_analytics import retention

ROOT = Path(__file__).resolve().parents[2]
DSN = os.environ.get("INGEST_TEST_DATABASE_URL")


@pytest.mark.parametrize(("raw", "days"), [("", 90), ("0", 0), ("8", 8), ("365", 365)])
def test_retention_days_parses_setting(monkeypatch: pytest.MonkeyPatch, raw: str, days: int) -> None:
    monkeypatch.setenv("POSITION_RETENTION_DAYS", raw)
    assert retention.retention_days() == days


@pytest.mark.parametrize("raw", ["-1", "3", "7"])
def test_retention_days_rejects_shorter_than_compression(monkeypatch: pytest.MonkeyPatch, raw: str) -> None:
    monkeypatch.setenv("POSITION_RETENTION_DAYS", raw)
    with pytest.raises(SystemExit):
        retention.retention_days()


def _policy(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT config->>'drop_after' FROM timescaledb_information.jobs "
        "WHERE proc_name = 'policy_retention' AND hypertable_name = 'vessel_positions'"
    ).fetchall()
    return [r[0] for r in rows]


@pytest.mark.skipif(not DSN, reason="INGEST_TEST_DATABASE_URL not set")
def test_apply_is_idempotent_and_can_be_switched_off() -> None:
    subprocess.run([sys.executable, "-m", "alembic", "-x", f"url={DSN}", "upgrade", "head"],
                   cwd=ROOT, check=True, capture_output=True)
    with psycopg.connect(DSN, autocommit=True) as conn:
        retention.apply(conn, 90)
        retention.apply(conn, 90)
        assert _policy(conn) == ["90 days"]
        retention.apply(conn, 30)
        assert _policy(conn) == ["30 days"]
        retention.apply(conn, 0)
        assert _policy(conn) == []
