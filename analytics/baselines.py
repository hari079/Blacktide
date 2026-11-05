"""Per-class (and per-area) behavioural baselines with sample sizes.

"Normal" is relative to vessel class and area, never a global threshold. A detector
that needs a baseline gets either a ``BaselineRef`` (with scope, n, percentiles, which
it copies into the anomaly evidence) or a refusal reason ("insufficient sample: n=37 <
500"), in which case it does not flag and the refusal is counted in the run log.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

import psycopg

METHOD = "aquatrace.baselines.v1"

# Minimum evidence before a baseline may be used: (samples, distinct vessels).
MIN_SAMPLE: dict[str, tuple[int, int]] = {
    "sog_underway_knots": (500, 20),
    "report_interval_s": (500, 20),
    "sharp_turns_per_hour": (100, 20),
}

_GROUPS = "GROUP BY GROUPING SETS ((cls, area), (cls))"

SQL: dict[str, str] = {
    "sog_underway_knots": """
        SELECT COALESCE(v.vessel_class, 'unknown') AS cls, COALESCE(vp.region, 'outside') AS area,
               vp.sog_knots AS x, vp.mmsi
        FROM vessel_positions vp LEFT JOIN vessels v USING (mmsi)
        WHERE vp.event_time > now() - %(days)s * interval '1 day'
          AND vp.sog_knots >= 1 AND NOT vp.suspect_jump AND vp.source = 'aisstream'
    """,
    "report_interval_s": """
        SELECT cls, area, x, mmsi FROM (
            SELECT COALESCE(v.vessel_class, 'unknown') AS cls, COALESCE(vp.region, 'outside') AS area, vp.mmsi,
                   extract(epoch FROM vp.event_time - lag(vp.event_time) OVER (PARTITION BY vp.mmsi
                                                                               ORDER BY vp.event_time)) AS x
            FROM vessel_positions vp LEFT JOIN vessels v USING (mmsi)
            WHERE vp.event_time > now() - %(days)s * interval '1 day' AND NOT vp.is_late
              AND vp.source = 'aisstream') q
        WHERE x > 0 AND x < 21600
    """,
    "sharp_turns_per_hour": """
        SELECT cls, area, count(*) FILTER (WHERE turn > 30)::float8 AS x, mmsi FROM (
            SELECT COALESCE(v.vessel_class, 'unknown') AS cls, COALESCE(vp.region, 'outside') AS area,
                   vp.mmsi, date_trunc('hour', vp.event_time) AS h,
                   abs(((vp.cog_degrees - lag(vp.cog_degrees) OVER w) + 540)::numeric %% 360 - 180) AS turn,
                   vp.sog_knots, lag(vp.sog_knots) OVER w AS prev_sog
            FROM vessel_positions vp LEFT JOIN vessels v USING (mmsi)
            WHERE vp.event_time > now() - %(days)s * interval '1 day' AND NOT vp.is_late
              AND vp.source = 'aisstream'
            WINDOW w AS (PARTITION BY vp.mmsi ORDER BY vp.event_time)) q
        WHERE sog_knots > 5 AND prev_sog > 5
        GROUP BY cls, area, mmsi, h HAVING count(*) >= 6
    """,
}

AGG = """
SELECT COALESCE(cls, 'all') AS vessel_class, COALESCE(area, 'all') AS area,
       count(*) AS n, count(DISTINCT mmsi) AS vessels,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY x) AS p50,
       percentile_cont(0.9) WITHIN GROUP (ORDER BY x) AS p90,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY x) AS p95,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY x) AS p99,
       percentile_cont(0.999) WITHIN GROUP (ORDER BY x) AS p999,
       avg(x) AS mean
FROM ({inner}) s
{groups}
"""

UPSERT = """
INSERT INTO baselines (metric, vessel_class, area, n, vessels, p50, p90, p95, p99, p999, mean,
                       window_days, computed_at, method)
VALUES (%(metric)s, %(vessel_class)s, %(area)s, %(n)s, %(vessels)s, %(p50)s, %(p90)s, %(p95)s, %(p99)s,
        %(p999)s, %(mean)s, %(days)s, now(), %(method)s)
ON CONFLICT (metric, vessel_class, area) DO UPDATE SET n = EXCLUDED.n, vessels = EXCLUDED.vessels,
    p50 = EXCLUDED.p50, p90 = EXCLUDED.p90, p95 = EXCLUDED.p95, p99 = EXCLUDED.p99, p999 = EXCLUDED.p999,
    mean = EXCLUDED.mean, window_days = EXCLUDED.window_days, computed_at = EXCLUDED.computed_at,
    method = EXCLUDED.method
"""

DENSITY = """
INSERT INTO class_density (vessel_class, cell_lat, cell_lon, positions, vessels, computed_at)
SELECT COALESCE(v.vessel_class, 'unknown'), floor(vp.lat * 10) / 10, floor(vp.lon * 10) / 10,
       count(*), count(DISTINCT vp.mmsi), now()
FROM vessel_positions vp LEFT JOIN vessels v USING (mmsi)
WHERE vp.event_time > now() - %(days)s * interval '1 day' AND vp.source = 'aisstream'
GROUP BY 1, 2, 3
"""


async def compute_baselines(conn: psycopg.AsyncConnection[Any], days: float = 7.0) -> dict[str, int]:
    """Recompute all baselines and the class density grid. Returns rows written per metric."""
    written: dict[str, int] = {}
    async with conn.transaction():
        for metric, inner in SQL.items():
            cur = await conn.execute(AGG.format(inner=inner, groups=_GROUPS), {"days": days})
            rows = await cur.fetchall()
            cols = [d.name for d in cur.description or []]
            await conn.execute("DELETE FROM baselines WHERE metric = %s", (metric,))
            for r in rows:
                rec = dict(zip(cols, r, strict=True)) if not isinstance(r, dict) else r
                await conn.execute(UPSERT, {**rec, "metric": metric, "days": days, "method": METHOD})
            written[metric] = len(rows)
        await conn.execute("DELETE FROM class_density")
        cur = await conn.execute(DENSITY, {"days": days})
        written["class_density_cells"] = cur.rowcount
    return written


@dataclass(frozen=True, slots=True)
class BaselineRef:
    metric: str
    vessel_class: str
    area: str
    n: int
    vessels: int
    p50: float | None
    p90: float | None
    p95: float | None
    p99: float | None
    p999: float | None
    computed_at: str

    def evidence(self) -> dict[str, Any]:
        return {k: (round(v, 3) if isinstance(v, float) else v) for k, v in asdict(self).items()}


class BaselineSet:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = {(r["metric"], r["vessel_class"], r["area"]): r for r in rows}

    @classmethod
    async def load(cls, conn: psycopg.AsyncConnection[Any]) -> BaselineSet:
        cur = await conn.execute("SELECT metric, vessel_class, area, n, vessels, p50, p90, p95, p99, p999, "
                                 "computed_at FROM baselines")
        cols = [d.name for d in cur.description or []]
        rows = [r if isinstance(r, dict) else dict(zip(cols, r, strict=True)) for r in await cur.fetchall()]
        return cls(rows)

    def get(self, metric: str, vessel_class: str | None, area: str | None) -> tuple[BaselineRef | None, str]:
        """Most specific sufficient baseline: (class, area) then (class, all). Never another class."""
        cls_ = vessel_class or "unknown"
        min_n, min_vessels = MIN_SAMPLE[metric]
        best_reason = f"no {metric} baseline for class '{cls_}'"
        for scope_area in ([area] if area else []) + ["all"]:
            r = self._rows.get((metric, cls_, scope_area))
            if r is None:
                continue
            if r["n"] < min_n or r["vessels"] < min_vessels:
                best_reason = (f"insufficient sample for {metric} ({cls_}, {scope_area}): n={r['n']}, "
                               f"vessels={r['vessels']}; need n>={min_n}, vessels>={min_vessels}")
                continue
            computed = r["computed_at"]
            return BaselineRef(metric, cls_, scope_area, r["n"], r["vessels"], r["p50"], r["p90"], r["p95"],
                               r["p99"], r["p999"],
                               computed.isoformat() if isinstance(computed, datetime) else str(computed)), "ok"
        return None, best_reason
