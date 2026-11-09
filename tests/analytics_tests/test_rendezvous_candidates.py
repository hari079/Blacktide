"""Rendezvous candidate pairing (spatial index per time bucket)."""

from __future__ import annotations

from analytics.worker import rendezvous_candidates


def pts(mmsi: int, lat: float, lon: float, buckets: range) -> list[dict[str, object]]:
    return [{"mmsi": mmsi, "b": b, "lat": lat, "lon": lon} for b in buckets]


def test_close_vessels_for_three_buckets_are_a_candidate() -> None:
    points = pts(1, 55.0, 12.0, range(3)) + pts(2, 55.0, 12.005, range(3))  # about 0.17 nm apart
    assert rendezvous_candidates(points) == [{"a": 1, "b": 2, "buckets": 3}]


def test_two_buckets_are_not_enough() -> None:
    points = pts(1, 55.0, 12.0, range(2)) + pts(2, 55.0, 12.005, range(2))
    assert rendezvous_candidates(points) == []


def test_distance_limit_and_bucket_alignment() -> None:
    far = pts(1, 55.0, 12.0, range(4)) + pts(2, 55.0, 12.02, range(4))  # about 0.69 nm apart
    assert rendezvous_candidates(far) == []
    apart_in_time = pts(1, 55.0, 12.0, range(0, 3)) + pts(2, 55.0, 12.005, range(3, 6))
    assert rendezvous_candidates(apart_in_time) == []
