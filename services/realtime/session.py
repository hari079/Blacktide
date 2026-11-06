"""Per-connection stream state: filtering, coalescing, throttling, clustering, seq.

Pure logic (time is passed in), so it is unit-tested without sockets.

* Updates for the same vessel are coalesced; a vessel is sent at most once per
  ``min_update_interval_s`` (default 0.5 s). Batches go out every ``batch_interval_s``.
* At most ``max_updates_per_delta`` vessels per delta; the rest stay pending
  (oldest-sent first next time), so payload size is bounded.
* Zoomed out (``zoom < cluster_below_zoom``) or too many vessels -> cluster mode:
  server-side grid clusters, refreshed every ``cluster_interval_s``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services.realtime.protocol import Limits, SubscribeMsg


@dataclass(frozen=True, slots=True)
class StreamLimits:
    min_update_interval_s: float = 0.5
    batch_interval_s: float = 0.1
    max_updates_per_delta: int = 1000
    max_vessels_before_clustering: int = 3000
    cluster_below_zoom: float = 7.0
    cluster_interval_s: float = 5.0
    heartbeat_s: float = 20.0
    idle_timeout_s: float = 75.0

    def public(self) -> Limits:
        return Limits(
            min_update_interval_s=self.min_update_interval_s, batch_interval_s=self.batch_interval_s,
            max_updates_per_delta=self.max_updates_per_delta,
            max_vessels_before_clustering=self.max_vessels_before_clustering,
            cluster_below_zoom=self.cluster_below_zoom, heartbeat_s=self.heartbeat_s,
            idle_timeout_s=self.idle_timeout_s,
        )


def cell_size_deg(zoom: float | None) -> float:
    """Cluster grid: ~4 cells across a 256 px tile at this zoom (at least 0.05 deg)."""
    z = 2.0 if zoom is None else max(0.0, zoom)
    return max(0.05, 90.0 / (2 ** z))


class StreamState:
    def __init__(self, limits: StreamLimits | None = None) -> None:
        self.limits = limits or StreamLimits()
        self.sub: SubscribeMsg | None = None
        self.seq = 0
        self.state: dict[int, dict[str, Any]] = {}     # latest matching in-bbox state per vessel
        self.known: set[int] = set()                    # vessels the client currently displays
        self.pending: dict[int, dict[str, Any]] = {}    # coalesced, not yet sent
        self.removed: set[int] = set()
        self.last_sent: dict[int, float] = {}
        self.anomalies: list[dict[str, Any]] = []
        self.clusters_dirty = False
        self.next_clusters = 0.0
        self.mode = "vessels"

    # -- subscription ---------------------------------------------------------------
    def next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def in_bbox(self, lat: float | None, lon: float | None) -> bool:
        if self.sub is None:
            return False
        if self.sub.bbox is None:
            return True
        if lat is None or lon is None:
            return False
        (lat1, lon1), (lat2, lon2) = self.sub.bbox
        if not lat1 <= lat <= lat2:
            return False
        return lon1 <= lon <= lon2 if lon1 <= lon2 else (lon >= lon1 or lon <= lon2)

    def matches(self, u: dict[str, Any]) -> bool:
        if self.sub is None:
            return False
        f = self.sub.filters
        if f.mmsi and u["mmsi"] not in f.mmsi:
            return False
        return not (f.class_ and u.get("vessel_class") not in f.class_)

    def wants(self, u: dict[str, Any]) -> bool:
        return self.matches(u) and self.in_bbox(u.get("lat"), u.get("lon"))

    def _stale_cutoff(self, now_utc: datetime) -> str:
        assert self.sub is not None
        return (now_utc - timedelta(minutes=self.sub.filters.seen_within_minutes)).isoformat()

    def snapshot(self, sub: SubscribeMsg, rows: list[dict[str, Any]], now_mono: float, now_utc: datetime,
                 reason: str) -> dict[str, Any]:
        """Reset state from DB rows (already filtered by bbox/filters/staleness) and build a snapshot."""
        self.sub = sub
        self.state = {r["mmsi"]: r for r in rows if self.wants(r)}
        self.pending.clear()
        self.removed.clear()
        self.anomalies.clear()
        self.mode = self._mode()
        if self.mode == "vessels":
            self.known = set(self.state)
            self.last_sent = dict.fromkeys(self.state, now_mono)
            vessels, clusters = list(self.state.values()), []
        else:
            self.known = set()
            self.last_sent = {}
            vessels, clusters = [], self.clusters()
            self.next_clusters = now_mono + self.limits.cluster_interval_s
            self.clusters_dirty = False
        return {"type": "snapshot", "seq": self.next_seq(), "ts": now_utc.isoformat(), "reason": reason,
                "mode": self.mode, "vessels": vessels, "clusters": clusters, "total": len(self.state)}

    def unsubscribe(self) -> None:
        self.sub = None
        self.state.clear()
        self.known.clear()
        self.pending.clear()
        self.removed.clear()
        self.last_sent.clear()
        self.anomalies.clear()

    def _mode(self) -> str:
        assert self.sub is not None
        zoomed_out = self.sub.zoom is not None and self.sub.zoom < self.limits.cluster_below_zoom
        too_many = len(self.state) > self.limits.max_vessels_before_clustering
        return "clusters" if zoomed_out or too_many else "vessels"

    # -- incoming events ----------------------------------------------------------------
    def on_positions(self, updates: list[dict[str, Any]]) -> None:
        if self.sub is None:
            return
        for u in updates:
            m = u["mmsi"]
            if self.wants(u):
                self.state[m] = u
                self.pending[m] = u
                self.removed.discard(m)
            elif m in self.state:
                del self.state[m]
                self.pending.pop(m, None)
                if m in self.known:
                    self.removed.add(m)
            self.clusters_dirty = True

    def on_anomaly(self, a: dict[str, Any]) -> bool:
        """Queue for the next delta; True if the client should also get anomaly_created."""
        if self.sub is None:
            return False
        if self.sub.filters.mmsi and a["mmsi"] not in self.sub.filters.mmsi:
            return False
        relevant = a["mmsi"] in self.state or self.in_bbox(a.get("lat"), a.get("lon"))
        if relevant:
            self.anomalies.append({k: a[k] for k in ("id", "mmsi", "type", "severity")})
        return relevant

    def wants_zone_event(self, ev: dict[str, Any]) -> bool:
        if self.sub is None:
            return False
        if self.sub.filters.mmsi and ev["mmsi"] not in self.sub.filters.mmsi:
            return False
        return self.in_bbox(ev["before"]["lat"], ev["before"]["lon"]) or self.in_bbox(
            ev["after"]["lat"], ev["after"]["lon"])

    # -- output ----------------------------------------------------------------------
    def clusters(self) -> list[dict[str, Any]]:
        size = cell_size_deg(self.sub.zoom if self.sub else None)
        cells: dict[tuple[int, int], dict[str, Any]] = {}
        for u in self.state.values():
            key = (math.floor(u["lat"] / size), math.floor(u["lon"] / size))
            c = cells.setdefault(key, {"lat": 0.0, "lon": 0.0, "count": 0, "classes": {}})
            c["lat"] += u["lat"]
            c["lon"] += u["lon"]
            c["count"] += 1
            cls = u.get("vessel_class") or "unknown"
            c["classes"][cls] = c["classes"].get(cls, 0) + 1
        return [{"cell": f"{size:g}:{k[0]}:{k[1]}", "lat": round(c["lat"] / c["count"], 5),
                 "lon": round(c["lon"] / c["count"], 5), "count": c["count"], "classes": c["classes"]}
                for k, c in sorted(cells.items())]

    def flush(self, now_mono: float, now_utc: datetime) -> dict[str, Any] | None:
        if self.sub is None:
            return None
        cutoff = self._stale_cutoff(now_utc)
        for m in [m for m, u in self.state.items() if u["event_time"] < cutoff]:
            del self.state[m]
            self.pending.pop(m, None)
            if m in self.known:
                self.removed.add(m)
            self.clusters_dirty = True

        if self.mode == "clusters":
            anomalies, self.anomalies = self.anomalies, []
            if not ((self.clusters_dirty and now_mono >= self.next_clusters) or anomalies):
                return None
            clusters = None
            if self.clusters_dirty and now_mono >= self.next_clusters:
                clusters = self.clusters()
                self.clusters_dirty = False
                self.next_clusters = now_mono + self.limits.cluster_interval_s
            self.pending.clear()
            self.removed.clear()
            return {"type": "delta", "seq": self.next_seq(), "ts": now_utc.isoformat(), "updates": [],
                    "removed": [], "anomalies": anomalies, "clusters": clusters, "pending": 0}

        ready = [m for m in self.pending
                 if now_mono - self.last_sent.get(m, -math.inf) >= self.limits.min_update_interval_s]
        ready.sort(key=lambda m: self.last_sent.get(m, -math.inf))
        send = ready[: self.limits.max_updates_per_delta]
        updates = [self.pending.pop(m) for m in send]
        for m in send:
            self.last_sent[m] = now_mono
            self.known.add(m)
        removed = sorted(self.removed)
        for m in removed:
            self.known.discard(m)
            self.last_sent.pop(m, None)
        self.removed.clear()
        anomalies, self.anomalies = self.anomalies, []
        if not (updates or removed or anomalies):
            return None
        return {"type": "delta", "seq": self.next_seq(), "ts": now_utc.isoformat(), "updates": updates,
                "removed": removed, "anomalies": anomalies, "clusters": None, "pending": len(self.pending)}


def utcnow() -> datetime:
    return datetime.now(UTC)
