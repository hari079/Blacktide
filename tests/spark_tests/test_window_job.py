"""Spark window metrics. Needs Java, so these run in the Spark container (see .github/workflows/ci.yml)."""

from __future__ import annotations

import json
import shutil
from datetime import UTC, datetime
from typing import Any

import pytest

pyspark = pytest.importorskip("pyspark")
pytestmark = pytest.mark.skipif(shutil.which("java") is None, reason="Spark needs Java")

from pyspark.sql import SparkSession  # noqa: E402
from pyspark.sql.types import BinaryType, StructField, StructType  # noqa: E402

from services.stream_processor.job import aggregate, metric_rows, parse_events  # noqa: E402


@pytest.fixture(scope="module")
def spark() -> Any:
    session = SparkSession.builder.master("local[2]").config("spark.sql.shuffle.partitions", "2").getOrCreate()
    yield session
    session.stop()


def frame(spark: Any, events: list[Any]) -> Any:
    rows = [((json.dumps(e) if isinstance(e, dict) else e).encode(),) for e in events]
    return spark.createDataFrame(rows, StructType([StructField("value", BinaryType())]))


def position(mmsi: int, minute: int, region: str | None = "english_channel", sog: float | None = 10.0, **extra: Any) -> dict[str, Any]:
    return {"mmsi": mmsi, "event_time": f"2026-11-06T10:{minute:02d}:30+00:00", "lat": 50.0, "lon": -1.0, "sog": sog,
            "suspect_jump": False, "region": region, "vessel_class": "cargo", **extra}


def test_parse_drops_bad_rows_and_gps_jumps(spark: Any) -> None:
    rows = parse_events(frame(spark, [position(1, 0), "not json", position(2, 0, suspect_jump=True)])).collect()
    assert [r.mmsi for r in rows] == [1]


def test_sliding_windows_overlap_and_count_vessels(spark: Any) -> None:
    events = parse_events(frame(spark, [position(1, 0, sog=10.0), position(2, 0, sog=20.0), position(1, 1, sog=30.0)]))
    rows = aggregate(events).collect()
    # 5-minute windows sliding each minute: an event falls in five windows.
    by_start = {r.window_start.minute: r for r in rows}
    assert len(rows) == 6
    shared = by_start[0]
    assert shared.positions == 3
    assert shared.active_vessels == 2
    assert shared.mean_sog_knots == pytest.approx(20.0)
    assert by_start[1].positions == 1  # window 10:01-10:06 holds only the later report


def test_regions_are_separate_and_missing_region_is_outside(spark: Any) -> None:
    rows = aggregate(parse_events(frame(spark, [position(1, 0), position(2, 0, region=None)]))).collect()
    assert {r.region for r in rows} == {"english_channel", "outside"}


def test_metric_rows_skip_missing_speed() -> None:
    start, end = datetime(2026, 11, 6, 10, 0, tzinfo=UTC), datetime(2026, 11, 6, 10, 5, tzinfo=UTC)
    rows = metric_rows([{"window_start": start, "window_end": end, "region": "x", "active_vessels": 2, "positions": 5,
                         "mean_sog_knots": None}])
    assert [r[2] for r in rows] == ["active_vessels", "positions"]
    assert rows[0][3] == '{"region": "x"}'
