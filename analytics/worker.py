"""Analytics worker: incremental, scheduled, never in the API request path.

    python -m analytics.worker          # run forever
    python -m analytics.worker --once   # one pass of every job (tests / cron)

Jobs (interval):
  baselines   30 min   per-class/area distributions + class density grid
  vessels      1 min   vessels with new positions: 24 h analytics snapshot, port calls, voyages,
                       per-vessel detectors (gaps, jumps, speed, course, loitering, identity, destination)
  dark         5 min   ongoing silences (vessel stopped reporting while others nearby still report)
  pairs        1 min   collision risk (CPA/TCPA)
  rendezvous  10 min   ship-to-ship rendezvous
  fleet        5 min   IMO conflicts across MMSIs
  zones        1 min   geofence alert rules (entry/exit/dwell)
  ml           5 min   Phase 7: fused risk score per active vessel, model anomalies (promoted models only)

Every run is logged in ``analytics_runs`` with findings created and suppressions by reason.
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from analytics import detectors as det
from analytics.baselines import BaselineSet, compute_baselines
from analytics.geo import haversine_nm
from analytics.places import PlaceIndex
from analytics.service import (
    compute_vessel_analytics,
    r1,
    row_to_fix,
    store_snapshot,
    store_voyages_and_calls,
)
from analytics.trajectory import Fix, gap_threshold_s
from ingest.regions import Region, load_regions
from ship_analytics.logging import configure_logging, get_logger

logger = get_logger("analytics.worker")
Conn = psycopg.AsyncConnection[dict[str, Any]]

INSERT_FINDING = """
INSERT INTO anomalies (mmsi, type, severity, score, detected_at, window_start, window_end, evidence, method,
                       status, source, geom, dedupe_key)
VALUES (%(mmsi)s, %(type)s, %(severity)s, %(score)s, now(), %(window_start)s, %(window_end)s, %(evidence)s,
        %(method)s, 'open', 'derived',
        CASE WHEN %(lat)s::float8 IS NULL THEN NULL
             ELSE ST_SetSRID(ST_MakePoint(%(lon)s, %(lat)s), 4326)::geography END, %(dedupe_key)s)
ON CONFLICT (dedupe_key) WHERE dedupe_key IS NOT NULL DO UPDATE SET
    window_end = EXCLUDED.window_end, evidence = EXCLUDED.evidence,
    severity = EXCLUDED.severity, score = EXCLUDED.score
RETURNING id, (xmax = 0) AS inserted
"""


class WorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", populate_by_name=True)

    database_url: str = Field(default="postgresql://ship@127.0.0.1:5433/ship",
                              validation_alias=AliasChoices("DATABASE_URL", "SHIP_DATABASE_URL"))
    regions_file: str = Field(default="config/regions.yaml",
                              validation_alias=AliasChoices("REGIONS_FILE", "SHIP_REGIONS_FILE"))
    log_level: str = Field(default="INFO", validation_alias=AliasChoices("LOG_LEVEL", "SHIP_LOG_LEVEL"))
    baseline_days: float = 7.0
    batch: int = 200
    # Recompute a vessel's 24 h analytics at most this often. Skipped vessels wait for the next run.
    vessel_min_interval_s: float = Field(default=300.0, validation_alias=AliasChoices(
        "VESSEL_MIN_INTERVAL_S", "SHIP_VESSEL_MIN_INTERVAL_S"))


class RunLog:
    def __init__(self, job: str) -> None:
        self.job = job
        self.started = datetime.now(UTC)
        self.created: Counter[str] = Counter()
        self.suppressed: Counter[str] = Counter()
        self.vessels = 0

    def suppress(self, items: list[det.Suppressed]) -> None:
        for s in items:
            self.suppressed[f"{s.type}: {s.reason.split(':')[0]}"] += 1


RENDEZVOUS_RADIUS_NM = 0.5
RENDEZVOUS_MIN_BUCKETS = 3


def rendezvous_candidates(points: list[dict[str, Any]]) -> list[dict[str, int]]:
    """Vessel pairs within ``RENDEZVOUS_RADIUS_NM`` in at least ``RENDEZVOUS_MIN_BUCKETS`` time buckets."""
    import numpy as np
    from sklearn.neighbors import BallTree

    by_bucket: dict[Any, list[dict[str, Any]]] = {}
    for p in points:
        by_bucket.setdefault(p["b"], []).append(p)
    together: Counter[tuple[int, int]] = Counter()
    radius = RENDEZVOUS_RADIUS_NM / 3440.065  # nautical miles -> radians on the Earth's surface
    for rows in by_bucket.values():
        if len(rows) < 2:
            continue
        coords = np.radians([[r["lat"], r["lon"]] for r in rows])
        tree = BallTree(coords, metric="haversine")
        for i, neighbours in enumerate(tree.query_radius(coords, r=radius)):
            for j in neighbours:
                a, b = rows[i]["mmsi"], rows[j]["mmsi"]
                if a < b:
                    together[(a, b)] += 1
    return [{"a": a, "b": b, "buckets": n} for (a, b), n in together.items() if n >= RENDEZVOUS_MIN_BUCKETS]


def boundary_distance_nm(regions: list[Region], lat: float, lon: float) -> float | None:
    """Distance (nm) from the point to the nearest edge of the subscription box that contains it."""
    best = None
    for r in regions:
        for (lat1, lon1), (lat2, lon2) in r.boxes:
            if lat1 <= lat <= lat2 and lon1 <= lon <= lon2:
                d = min(haversine_nm(lat, lon, lat1, lon), haversine_nm(lat, lon, lat2, lon),
                        haversine_nm(lat, lon, lat, lon1), haversine_nm(lat, lon, lat, lon2))
                best = d if best is None else min(best, d)
    return best


class AnalyticsWorker:
    def __init__(self, settings: WorkerSettings, jobs: set[str] | None = None) -> None:
        self.jobs = jobs
        self._pending: dict[int, dict[str, Any]] = {}
        self._last_done: dict[int, float] = {}
        self.s = settings
        self.regions = load_regions(settings.regions_file, allow_global=True) if settings.regions_file else []
        self.places = PlaceIndex([])
        self.baselines = BaselineSet([])
        self.vessel_mark: datetime | None = None
        self.zone_mark: datetime | None = None
        self.port_names: dict[str, dict[str, Any]] = {}
        self.outages: list[tuple[datetime, datetime]] = []

    async def conn(self) -> Conn:
        return await psycopg.AsyncConnection.connect(self.s.database_url, autocommit=True, row_factory=dict_row)

    # -- helpers ------------------------------------------------------------------------------
    async def save(self, conn: Conn, findings: list[det.Finding], log: RunLog) -> None:
        for f in findings:
            cur = await conn.execute(INSERT_FINDING, {
                "mmsi": f.mmsi, "type": f.type, "severity": f.severity, "score": f.score,
                "window_start": f.window_start, "window_end": f.window_end,
                "evidence": json.dumps(f.evidence, default=str), "method": f.method,
                "lat": f.lat, "lon": f.lon, "dedupe_key": f.dedupe_key})
            row = await cur.fetchone()
            if row and row["inserted"]:
                log.created[f.type] += 1
                await self.trigger(conn, row["id"], f)

    async def trigger(self, conn: Conn, anomaly_id: int, f: det.Finding) -> None:
        """A serious new finding asks the investigation agents for an automatic brief (signed trigger)."""
        from investigation import triggers

        if not triggers.qualifies(f.type, f.severity):
            return
        try:
            if await triggers.publish(conn, anomaly_id, f.mmsi, f.type, f.severity, (f.evidence or {}).get("summary")):
                logger.info("trigger published for anomaly %s (%s, %s)", anomaly_id, f.type, f.severity)
        except psycopg.Error as exc:  # the outbox is optional: detection never fails because of it
            logger.warning("trigger not published for anomaly %s: %s", anomaly_id, exc)

    async def finish(self, conn: Conn, log: RunLog, error: str | None = None) -> None:
        await conn.execute(
            "INSERT INTO analytics_runs (job, started_at, finished_at, vessels, created, suppressed, error) "
            "VALUES (%s, %s, now(), %s, %s, %s, %s)",
            (log.job, log.started, log.vessels, json.dumps(log.created), json.dumps(log.suppressed), error))

    async def refresh_context(self, conn: Conn) -> None:
        await self.load_outages(conn)
        self.places = await PlaceIndex.load(conn)
        self.baselines = await BaselineSet.load(conn)
        cur = await conn.execute("SELECT upper(name) AS n, id, name, ST_Y(center::geometry) AS lat, "
                                 "ST_X(center::geometry) AS lon FROM ports")
        names: dict[str, list[dict[str, Any]]] = {}
        for r in await cur.fetchall():
            names.setdefault(r["n"], []).append(r)
        # Only unambiguous names: "PORTSMOUTH" exists in GB and US, so it is not matched.
        self.port_names = {n: rs[0] for n, rs in names.items() if len(rs) == 1}

    async def load_outages(self, conn: Conn, hours: int = 48, min_gap_min: int = 5) -> None:
        """Periods in which AquaTrace received nothing at all (our own downtime or a feed outage)."""
        cur = await conn.execute("""
            WITH m AS (SELECT time_bucket('1 minute', received_at) AS b FROM vessel_positions
                       WHERE received_at > now() - make_interval(hours => %s) GROUP BY 1),
                 g AS (SELECT b, lead(b) OVER (ORDER BY b) AS nb FROM m)
            SELECT b + interval '1 minute' AS start, nb AS end FROM g
            WHERE nb - b > make_interval(mins => %s) ORDER BY b""", (hours, min_gap_min))
        self.outages = [(r["start"], r["end"]) for r in await cur.fetchall()]
        cur = await conn.execute("SELECT max(received_at) AS last FROM vessel_positions")
        row = await cur.fetchone()
        last = row["last"] if row else None
        now = (await (await conn.execute("SELECT now() AS n")).fetchone() or {"n": None})["n"]
        if last is not None and now is not None and (now - last).total_seconds() > min_gap_min * 60:
            self.outages.append((last, now))  # currently not receiving anything

    def outage_overlap_min(self, start: datetime, end: datetime) -> float:
        total = 0.0
        for a, b in self.outages:
            lo, hi = max(a, start), min(b, end)
            if hi > lo:
                total += (hi - lo).total_seconds() / 60
        return round(total, 1)

    async def enrich_gaps(self, conn: Conn, mmsi: int, gaps: list[dict[str, Any]]) -> None:
        for g in gaps:
            g["ingestion_outage_min"] = self.outage_overlap_min(datetime.fromisoformat(g["start"]),
                                                                datetime.fromisoformat(g["end"]))
            lk = g["last_known"]
            cur = await conn.execute("""
                SELECT count(DISTINCT mmsi) AS n FROM vessel_positions
                WHERE event_time > %s AND event_time < %s AND mmsi <> %s
                  AND ST_DWithin(geom, ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography, 37040)""",
                (g["start"], g["end"], mmsi, lk["lon"], lk["lat"]))
            row = await cur.fetchone()
            g["coverage_vessels"] = row["n"] if row else 0
            d = boundary_distance_nm(self.regions, lk["lat"], lk["lon"])
            g["near_boundary"] = d is not None and d < 15
            g["boundary_distance_nm"] = None if d is None else round(d, 1)

    # -- jobs ---------------------------------------------------------------------------------
    async def job_baselines(self, conn: Conn) -> RunLog:
        log = RunLog("baselines")
        written = await compute_baselines(conn, self.s.baseline_days)
        log.created.update(written)
        self.baselines = await BaselineSet.load(conn)
        return log

    async def job_vessels(self, conn: Conn) -> RunLog:
        from services.api.v1.schemas import VesselAnalytics  # same JSON shape the API serves

        log = RunLog("vessels")
        await self.refresh_context(conn)
        cur = await conn.execute("SELECT now() AS n")
        now = (await cur.fetchone() or {"n": datetime.now(UTC)})["n"]
        since = (self.vessel_mark or now - timedelta(hours=1)) - timedelta(seconds=30)
        cur = await conn.execute("""
            SELECT vl.mmsi, vl.region, v.vessel_class, v.length_m, v.destination
            FROM vessel_latest vl LEFT JOIN vessels v USING (mmsi)
            WHERE vl.updated_at > %s ORDER BY vl.updated_at""", (since,))
        for row in await cur.fetchall():
            self._pending[row["mmsi"]] = row
        self.vessel_mark = now
        mono = time.monotonic()
        vessels = [v for m, v in self._pending.items()
                   if mono - self._last_done.get(m, -math.inf) >= self.s.vessel_min_interval_s]
        for v in vessels:
            del self._pending[v["mmsi"]]
            self._last_done[v["mmsi"]] = mono
        log.suppressed["vessels: deferred (recomputed < interval ago)"] = len(self._pending)
        start = now - timedelta(hours=24)
        for i in range(0, len(vessels), self.s.batch):
            batch = vessels[i:i + self.s.batch]
            mmsis = [v["mmsi"] for v in batch]
            cur = await conn.execute("""
                SELECT mmsi, event_time, lat, lon, sog_knots, cog_degrees, heading_degrees, nav_status, suspect_jump
                FROM vessel_positions WHERE mmsi = ANY(%s) AND event_time >= %s AND event_time < %s
                ORDER BY mmsi, event_time""", (mmsis, start, now))
            fixes: dict[int, list[Fix]] = {}
            for r in await cur.fetchall():
                fixes.setdefault(r["mmsi"], []).append(row_to_fix(r))
            cur = await conn.execute("""
                SELECT mmsi, observed_at, msg_type, name, call_sign, imo, ship_type_code FROM vessel_static_history
                WHERE mmsi = ANY(%s) AND observed_at > %s - interval '7 days'""", (mmsis, now))
            statics: dict[int, list[dict[str, Any]]] = {}
            for r in await cur.fetchall():
                statics.setdefault(r["mmsi"], []).append(r)
            for v in batch:
                f = fixes.get(v["mmsi"], [])
                if not f:
                    continue
                log.vessels += 1
                payload, voyages = await compute_vessel_analytics(conn, v["mmsi"], "24h", self.places, end=now, fixes=f)
                model = VesselAnalytics.model_validate(payload)
                await store_snapshot(conn, v["mmsi"], "24h", model.model_dump(mode="json", by_alias=True), model.method)
                calls, voys = await store_voyages_and_calls(conn, v["mmsi"], payload, voyages)
                log.created["port_calls"] += calls
                log.created["voyages"] += voys
                gaps = payload["ais_gaps"]
                await self.enrich_gaps(conn, v["mmsi"], gaps)
                ctx = det.VesselContext(mmsi=v["mmsi"], vessel_class=v["vessel_class"], area=v["region"],
                                        fixes=f, length_m=v["length_m"],
                                        static_history=statics.get(v["mmsi"], []), place=self.places.lookup)
                dest = self.port_names.get((v["destination"] or "").strip().upper())
                findings, suppressed = det.run_vessel_detectors(ctx, gaps, self.baselines, gap_threshold_s(f), dest)
                log.suppress(suppressed)
                await self.save(conn, findings, log)
        return log

    async def job_dark(self, conn: Conn) -> RunLog:
        """Vessels currently silent although other vessels around their last position still report."""
        log = RunLog("dark")
        await self.load_outages(conn)
        cur = await conn.execute("""
            SELECT vl.mmsi, vl.region, v.vessel_class, vl.event_time, vl.lat, vl.lon, vl.sog_knots,
                   vl.cog_degrees, vl.nav_status, now() AS now,
                   (SELECT count(DISTINCT o.mmsi) FROM vessel_latest o
                    WHERE o.mmsi <> vl.mmsi AND o.event_time > now() - interval '30 minutes'
                      AND ST_DWithin(o.geom::geography, vl.geom::geography, 37040)) AS nearby
            FROM vessel_latest vl LEFT JOIN vessels v USING (mmsi)
            WHERE vl.event_time BETWEEN now() - interval '24 hours' AND now() - interval '30 minutes'
              AND vl.source = 'aisstream'""")
        for r in await cur.fetchall():
            log.vessels += 1
            last = {"t": r["event_time"].isoformat(), "lat": r["lat"], "lon": r["lon"], "sog": r1(r["sog_knots"]),
                    "cog": r1(r["cog_degrees"]), "nav_status": r["nav_status"]}
            d = boundary_distance_nm(self.regions, r["lat"], r["lon"])
            if any(b >= r["now"] - timedelta(minutes=5) for _, b in self.outages):
                log.suppressed["ais_gap: AquaTrace is not receiving data right now"] += 1
                continue
            # Silence only counts from when we were listening: after the last outage that followed the fix.
            listening_since = max([r["event_time"], *[b for a, b in self.outages if b > r["event_time"]]])
            gap = {"start": listening_since.isoformat(), "end": r["now"].isoformat(),
                   "duration_min": round((r["now"] - listening_since).total_seconds() / 60, 1),
                   "last_known": last, "resumed": None, "ongoing": True, "coverage_vessels": r["nearby"],
                   "near_boundary": d is not None and d < 15,
                   "silence_counted_from": listening_since.isoformat(),
                   "ingestion_outage_min": 0.0}
            if listening_since > r["event_time"]:
                gap["note"] = ("last fix preceded an AquaTrace ingestion outage; silence is counted only from "
                               "when reception resumed")
            if r["nav_status"] in (1, 5):
                log.suppressed["ais_gap: at anchor/moored (reduced reporting rate)"] += 1
                continue
            ctx = det.VesselContext(mmsi=r["mmsi"], vessel_class=r["vessel_class"], area=r["region"], fixes=[])
            findings, suppressed = det.detect_going_dark(ctx, [gap], self.baselines)
            log.suppress(suppressed)
            await self.save(conn, findings, log)
        return log

    async def job_pairs(self, conn: Conn) -> RunLog:
        log = RunLog("pairs")
        cur = await conn.execute("""
            SELECT a.mmsi AS a, b.mmsi AS b, va.length_m AS alen, vb.length_m AS blen,
                   a.event_time AS at, a.lat AS alat, a.lon AS alon, a.sog_knots AS asog, a.cog_degrees AS acog,
                   b.event_time AS bt, b.lat AS blat, b.lon AS blon, b.sog_knots AS bsog, b.cog_degrees AS bcog
            FROM vessel_latest a JOIN vessel_latest b
              ON a.mmsi < b.mmsi AND ST_DWithin(a.geom::geography, b.geom::geography, 5556)
            LEFT JOIN vessels va ON va.mmsi = a.mmsi LEFT JOIN vessels vb ON vb.mmsi = b.mmsi
            WHERE a.event_time > now() - interval '3 minutes' AND b.event_time > now() - interval '3 minutes'
              AND a.sog_knots >= 3 AND b.sog_knots >= 3""")
        for r in await cur.fetchall():
            log.vessels += 1
            fa = Fix(t=r["at"], lat=r["alat"], lon=r["alon"], sog=r1(r["asog"]), cog=r1(r["acog"]))
            fb = Fix(t=r["bt"], lat=r["blat"], lon=r["blon"], sog=r1(r["bsog"]), cog=r1(r["bcog"]))
            f, s = det.detect_collision_risk(r["a"], r["b"], fa, fb, self.places.lookup,
                                             a_len=r["alen"], b_len=r["blen"])
            log.suppress(s)
            await self.save(conn, f, log)
        return log

    async def job_rendezvous(self, conn: Conn) -> RunLog:
        log = RunLog("rendezvous")
        # Candidates: slow vessels within 0.5 nm in the same 10-minute bucket, in at least 3 buckets of
        # the last 3 h. The database returns one point per vessel per bucket; the pairing uses a spatial
        # index per bucket, so a busy anchorage costs n log n instead of n^2.
        cur = await conn.execute("""
            SELECT DISTINCT ON (mmsi, b) mmsi, b, lat, lon
            FROM (SELECT mmsi, time_bucket('10 minutes', event_time) AS b, event_time, lat, lon
                  FROM vessel_positions
                  WHERE event_time > now() - interval '3 hours' AND sog_knots < 3 AND NOT suspect_jump) p
            ORDER BY mmsi, b, event_time DESC""")
        points = await cur.fetchall()
        # The detector suppresses meetings inside ports and anchorages; drop those points up front.
        at_sea = [p for p in points if self.places.lookup(p["lat"], p["lon"]) is None]
        log.suppressed["rendezvous: inside port or anchorage"] += len(points) - len(at_sea)
        pairs = rendezvous_candidates(at_sea)
        log.vessels = len(pairs)
        now = datetime.now(UTC)
        start = now - timedelta(hours=3)
        for p in pairs:
            cur = await conn.execute("""
                SELECT vp.mmsi, v.vessel_class, v.length_m, vp.event_time, vp.lat, vp.lon, vp.sog_knots, vp.cog_degrees,
                       vp.heading_degrees, vp.nav_status, vp.suspect_jump
                FROM vessel_positions vp LEFT JOIN vessels v USING (mmsi)
                WHERE vp.mmsi = ANY(%s) AND vp.event_time > %s ORDER BY vp.event_time""", ([p["a"], p["b"]], start))
            rows = await cur.fetchall()
            track_a = [row_to_fix(r) for r in rows if r["mmsi"] == p["a"]]
            track_b = [row_to_fix(r) for r in rows if r["mmsi"] == p["b"]]
            cls = {r["mmsi"]: r["vessel_class"] for r in rows}
            lengths = {r["mmsi"]: r["length_m"] for r in rows}
            f, s = det.detect_rendezvous(p["a"], p["b"], cls.get(p["a"]), cls.get(p["b"]), track_a, track_b,
                                         start, now, self.places.lookup,
                                         a_len=lengths.get(p["a"]), b_len=lengths.get(p["b"]))
            log.suppress(s)
            await self.save(conn, f, log)
        return log

    async def job_fleet(self, conn: Conn) -> RunLog:
        log = RunLog("fleet")
        cur = await conn.execute("""
            SELECT v.imo, vl.mmsi, vl.lat, vl.lon, vl.event_time
            FROM vessel_latest vl JOIN vessels v USING (mmsi)
            WHERE v.imo IN (SELECT v2.imo FROM vessels v2 JOIN vessel_latest l2 USING (mmsi)
                            WHERE v2.imo IS NOT NULL AND l2.event_time > now() - interval '1 hour'
                            GROUP BY v2.imo HAVING count(DISTINCT v2.mmsi) > 1)
              AND vl.event_time > now() - interval '1 hour'""")
        rows = await cur.fetchall()
        log.vessels = len(rows)
        f, _ = det.detect_imo_conflicts(rows)
        await self.save(conn, f, log)
        return log

    async def job_zones(self, conn: Conn) -> RunLog:
        log = RunLog("zones")
        cur = await conn.execute("SELECT now() AS n")
        now = (await cur.fetchone() or {"n": datetime.now(UTC)})["n"]
        since = (self.zone_mark or now - timedelta(minutes=10)) - timedelta(seconds=30)
        self.zone_mark = now
        cur = await conn.execute("SELECT id, name, kind, alert_rules FROM zones WHERE alert_rules <> '{}'::jsonb")
        for z in await cur.fetchall():
            rules = z["alert_rules"]
            on = set(rules.get("on", []))
            classes = set(rules.get("classes", []))
            sev = rules.get("severity", "low")
            if on & {"entry", "exit"}:
                cur = await conn.execute("""
                    WITH z AS (SELECT geom FROM zones WHERE id = %(id)s),
                    pos AS (SELECT vp.mmsi, vp.event_time, vp.lat, vp.lon, vp.sog_knots, ST_Covers(z.geom, vp.geom) AS inside
                            FROM vessel_positions vp, z
                            WHERE vp.event_time > %(since)s - interval '30 minutes' AND NOT vp.is_late
                              AND ST_DWithin(vp.geom, z.geom, 20000)),
                    t AS (SELECT *, lag(inside) OVER w AS prev_inside, lag(event_time) OVER w AS prev_t,
                                 lag(lat) OVER w AS prev_lat, lag(lon) OVER w AS prev_lon
                          FROM pos WINDOW w AS (PARTITION BY mmsi ORDER BY event_time))
                    SELECT t.*, v.vessel_class FROM t LEFT JOIN vessels v USING (mmsi)
                    WHERE prev_inside IS NOT NULL AND inside <> prev_inside AND event_time > %(since)s""",
                    {"id": z["id"], "since": since})
                for e in await cur.fetchall():
                    kind = "entry" if e["inside"] else "exit"
                    if kind not in on or (classes and e["vessel_class"] not in classes):
                        continue
                    log.vessels += 1
                    await self.save(conn, [det.Finding(
                        mmsi=e["mmsi"], type="zone_alert", severity=sev, score=0.5, window_start=e["prev_t"],
                        window_end=e["event_time"], lat=e["lat"], lon=e["lon"], method="rule.zone_alert.v1",
                        dedupe_key=f"zone_alert:{z['id']}:{e['mmsi']}:{kind}:{e['event_time'].isoformat()}",
                        evidence={"summary": f"{kind.title()} into zone '{z['name']}'" if kind == "entry"
                                  else f"Exit from zone '{z['name']}'",
                                  "rule": rules, "zone_id": z["id"], "zone_name": z["name"],
                                  "before": {"t": e["prev_t"].isoformat(), "lat": e["prev_lat"], "lon": e["prev_lon"]},
                                  "after": {"t": e["event_time"].isoformat(), "lat": e["lat"], "lon": e["lon"],
                                            "sog": e["sog_knots"]}})], log)
            if rules.get("max_dwell_min"):
                cur = await conn.execute("""
                    WITH z AS (SELECT geom FROM zones WHERE id = %(id)s)
                    SELECT vl.mmsi, v.vessel_class, vl.lat, vl.lon, vl.event_time,
                           COALESCE((SELECT max(p.event_time) FROM vessel_positions p, z
                                     WHERE p.mmsi = vl.mmsi AND p.event_time > now() - interval '24 hours'
                                       AND NOT ST_Covers(z.geom, p.geom)),
                                    (SELECT min(p.event_time) FROM vessel_positions p
                                     WHERE p.mmsi = vl.mmsi AND p.event_time > now() - interval '24 hours')) AS since
                    FROM vessel_latest vl LEFT JOIN vessels v USING (mmsi), z
                    WHERE ST_Covers(z.geom, vl.geom::geography) AND vl.event_time > now() - interval '1 hour'""",
                    {"id": z["id"]})
                for r in await cur.fetchall():
                    dwell = (r["event_time"] - r["since"]).total_seconds() / 60 if r["since"] else 0
                    if dwell < rules["max_dwell_min"] or (classes and r["vessel_class"] not in classes):
                        continue
                    log.vessels += 1
                    await self.save(conn, [det.Finding(
                        mmsi=r["mmsi"], type="zone_dwell", severity=sev, score=round(min(1.0, dwell / (2 * rules["max_dwell_min"])), 3),
                        window_start=r["since"], window_end=r["event_time"], lat=r["lat"], lon=r["lon"],
                        method="rule.zone_dwell.v1",
                        dedupe_key=f"zone_dwell:{z['id']}:{r['mmsi']}:{r['since'].isoformat()}",
                        evidence={"summary": f"Inside zone '{z['name']}' for {dwell:.0f} min (limit {rules['max_dwell_min']})",
                                  "rule": rules, "zone_id": z["id"], "dwell_min": round(dwell, 1),
                                  "inside_since": r["since"].isoformat(), "latest_fix_time": r["event_time"].isoformat()})],
                        log)
        return log


    async def job_ml(self, conn: Conn) -> RunLog:
        """Phase 7 scoring with promoted models: fused risk per active vessel + model anomalies."""
        from models import serving

        log = RunLog("ml")
        cur = await conn.execute("""
            SELECT vl.mmsi FROM vessel_latest vl
            WHERE vl.event_time > now() - interval '15 minutes' AND vl.source = 'aisstream'""")
        mmsis = [r["mmsi"] for r in await cur.fetchall()]
        for mmsi in mmsis:
            win, reason = await serving.live_window(conn, self.s.database_url, mmsi)
            cur = await conn.execute("""
                SELECT id, type, severity FROM anomalies
                WHERE mmsi = %s AND status = 'open' AND type <> 'ml_anomaly'
                  AND detected_at > now() - interval '24 hours'""", (mmsi,))
            anomalies = await cur.fetchall()
            r = serving.risk(win, reason, anomalies, mmsi)
            log.vessels += 1
            if win is None:
                log.suppressed[f"ml: {reason}"] += 1
            await conn.execute("""
                INSERT INTO risk_scores (mmsi, computed_at, risk_score, level, contributions, thresholds,
                                         model_versions, window_end, method)
                VALUES (%s, now(), %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (mmsi) DO UPDATE SET computed_at = now(), risk_score = EXCLUDED.risk_score,
                    level = EXCLUDED.level, contributions = EXCLUDED.contributions,
                    thresholds = EXCLUDED.thresholds, model_versions = EXCLUDED.model_versions,
                    window_end = EXCLUDED.window_end, method = EXCLUDED.method""",
                (mmsi, r["risk_score"], r["level"], json.dumps(r["contributions"], default=str),
                 json.dumps(r["thresholds"]), json.dumps(r["model_versions"]),
                 (r["window"] or {}).get("end"), r["method"]))
            await conn.execute("""
                INSERT INTO risk_history (mmsi, computed_at, risk_score, level, contributions)
                VALUES (%s, now(), %s, %s, %s) ON CONFLICT DO NOTHING""",
                (mmsi, r["risk_score"], r["level"], json.dumps(r["contributions"], default=str)))
            log.created[f"risk_{r['level'].lower()}"] += 1
            ml = next((c.get("evidence") for c in r["contributions"]
                       if c["signal"] == "ml_anomaly" and c.get("available")), None)
            if win is not None and ml and ml.get("alert"):
                end = datetime.fromisoformat(win.last["t"])
                bucket = end.replace(minute=end.minute - end.minute % 30, second=0, microsecond=0)
                top = ", ".join(f"{a['feature']} (p{a['training_percentile'] * 100:.0f})" for a in ml["attribution"][:3])
                await self.save(conn, [det.Finding(
                    mmsi=mmsi, type="ml_anomaly", severity="medium" if ml["percentile"] >= 0.999 else "low",
                    score=round(float(ml["percentile"]), 4), window_start=end - timedelta(minutes=30), window_end=end,
                    lat=win.last["lat"], lon=win.last["lon"], method=f"model.anomaly_iforest@{ml['version']}",
                    dedupe_key=f"ml_anomaly:{mmsi}:{bucket.isoformat()}",
                    evidence={"summary": f"Behaviour in the last 30 min is unusual (calibration percentile "
                                         f"{ml['percentile']:.4f}); driven by {top or 'several features'}",
                              "rule": "Isolation Forest score >= calibrated threshold (1% alert rate on the "
                                      "calibration split)",
                              "model": ml, "last_fix": win.last})], log)
        return log

    # -- scheduling ----------------------------------------------------------------------------
    def schedule(self) -> list[tuple[str, float, Callable[[Conn], Awaitable[RunLog]]]]:
        return [("baselines", 1800, self.job_baselines), ("vessels", 60, self.job_vessels),
                ("dark", 300, self.job_dark), ("pairs", 60, self.job_pairs),
                ("rendezvous", 600, self.job_rendezvous),
                ("fleet", 300, self.job_fleet), ("zones", 60, self.job_zones), ("ml", 300, self.job_ml)]

    async def run_job(self, conn: Conn, name: str, fn: Callable[[Conn], Awaitable[RunLog]]) -> RunLog:
        t0 = time.perf_counter()
        try:
            log = await fn(conn)
            await self.finish(conn, log)
        except psycopg.OperationalError:
            raise
        except Exception as exc:  # one failing job must not stop the others
            logger.exception("job %s failed", name)
            log = RunLog(name)
            await self.finish(conn, log, f"{type(exc).__name__}: {exc}"[:500])
        logger.info("job %s: %.1fs vessels=%d created=%s suppressed=%d", name, time.perf_counter() - t0,
                    log.vessels, dict(log.created), sum(log.suppressed.values()))
        return log

    async def run(self, once: bool = False, stop: asyncio.Event | None = None) -> dict[str, RunLog]:
        stop = stop or asyncio.Event()
        schedule = [j for j in self.schedule() if self.jobs is None or j[0] in self.jobs]
        due = dict.fromkeys((n for n, _, _ in schedule), 0.0)
        results: dict[str, RunLog] = {}
        conn: Conn | None = None
        while not stop.is_set():
            try:
                if conn is None or conn.closed:
                    conn = await self.conn()
                    await self.refresh_context(conn)
                for name, every, fn in schedule:
                    if time.monotonic() >= due[name]:
                        results[name] = await self.run_job(conn, name, fn)
                        due[name] = time.monotonic() + every
            except psycopg.OperationalError as exc:
                logger.warning("database unavailable: %s", exc)
                conn = None
            if once:
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=5)
            except TimeoutError:
                pass
        if conn is not None:
            await conn.close()
        return results


def main(argv: list[str] | None = None) -> None:
    import argparse

    ap = argparse.ArgumentParser(description="AquaTrace analytics worker")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--jobs", help="comma-separated jobs to run (default: all), e.g. ml")
    args = ap.parse_args(argv)
    settings = WorkerSettings()
    configure_logging(settings.log_level, "json")
    jobs = {j.strip() for j in args.jobs.split(",")} if args.jobs else None
    coro = AnalyticsWorker(settings, jobs).run(once=args.once)
    if sys.platform == "win32":
        asyncio.run(coro, loop_factory=lambda: asyncio.SelectorEventLoop())
    else:
        asyncio.run(coro)


if __name__ == "__main__":
    main()
