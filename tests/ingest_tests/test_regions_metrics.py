from __future__ import annotations

from pathlib import Path

import pytest

from ingest.aisstream_client import backoff_delay
from ingest.metrics import RateMeter
from ingest.regions import box_area, load_regions, region_of, subscription_boxes

ROOT = Path(__file__).resolve().parents[2]


def test_default_regions_file() -> None:
    regions = load_regions(ROOT / "config" / "regions.yaml")
    ids = [r.id for r in regions]
    assert "global" not in ids
    assert {"english_channel", "danish_straits", "north_sea", "us_east_coast", "singapore_malacca"} <= set(ids)
    boxes = subscription_boxes(regions)
    assert all(len(b) == 2 and len(b[0]) == 2 for b in boxes)
    assert region_of(regions, 1.25, 103.8) == "singapore_malacca"
    assert region_of(regions, 50.9, -1.3) == "english_channel"
    assert region_of(regions, 55.7, 12.6) == "danish_straits"
    assert region_of(regions, -40, 0) == "outside"


def test_default_subscription_fits_the_free_feed_tier() -> None:
    regions = load_regions(ROOT / "config" / "regions.yaml")
    # Open Waters rejects the whole subscription above 400 square degrees.
    assert box_area(subscription_boxes(regions)) <= 400
    for region in regions:
        assert region.subscribe, f"{region.id} would request its full box"
        for (lat_min, lon_min), (lat_max, lon_max) in region.subscribe:
            assert region.contains(lat_min, lon_min) and region.contains(lat_max, lon_max)


def test_subscribe_boxes_replace_the_region_box_for_the_feed_only(tmp_path: Path) -> None:
    f = tmp_path / "r.yaml"
    f.write_text("regions:\n  - id: x\n    name: X\n    boxes: [[[0, 0], [10, 10]]]\n    subscribe: [[[1, 1], [2, 3]]]\n")
    regions = load_regions(f)
    assert subscription_boxes(regions) == [[[1.0, 1.0], [2.0, 3.0]]]
    assert box_area(subscription_boxes(regions)) == 2
    assert region_of(regions, 9, 9) == "x"


def test_global_requires_flag(tmp_path: Path) -> None:
    f = tmp_path / "r.yaml"
    f.write_text("regions:\n  - id: g\n    name: G\n    global: true\n    boxes: [[[-90, -180], [90, 180]]]\n")
    with pytest.raises(ValueError, match="INGEST_ALLOW_GLOBAL"):
        load_regions(f)
    assert load_regions(f, allow_global=True)[0].id == "g"


def test_bad_box_rejected(tmp_path: Path) -> None:
    f = tmp_path / "r.yaml"
    f.write_text("regions:\n  - id: x\n    name: X\n    boxes: [[[10, 0], [5, 1]]]\n")
    with pytest.raises(ValueError):
        load_regions(f)


def test_rate_meter_window() -> None:
    m = RateMeter(window_s=10)
    for t in range(10):
        m.mark("PositionReport", 2, now=1000 + t)
    assert m.rates(now=1009) == {"PositionReport": 2.0}
    assert m.rates(now=1030) == {}


def test_backoff_grows_and_caps() -> None:
    upper = lambda lo, hi: hi  # noqa: E731 - deterministic "rng"
    assert backoff_delay(0, 1.0, 60.0, upper) == 1.0
    assert backoff_delay(3, 1.0, 60.0, upper) == 8.0
    assert backoff_delay(20, 1.0, 60.0, upper) == 60.0
    assert 0.5 <= backoff_delay(5, 1.0, 60.0) <= 32.0
