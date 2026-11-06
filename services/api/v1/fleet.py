"""``/api/v1/fleet``: KPIs and traffic density."""

from __future__ import annotations

import math
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query

from services.api.v1.auth import Viewer
from services.api.v1.common import Envelope, make_meta, parse_bbox, window_seconds
from services.api.v1.db import fetch_all, fetch_one, get_conn
from services.api.v1.queries import DBConn
from services.api.v1.schemas import DensityCollection, FleetSummary, RegionCoverage, WindowMetric

router = APIRouter(prefix="/api/v1/fleet", tags=["fleet"])
Conn = Annotated[DBConn, Depends(get_conn)]


def _bbox_sql(box: tuple[float, float, float, float] | None, col: str) -> tuple[str, list[Any]]:
    if not box:
        return "", []
    return (f" AND {col} && ST_MakeEnvelope(%s, %s, %s, %s, 4326)::geography",
            [box[1], box[0], box[3], box[2]])


@router.get("/summary", response_model=Envelope[FleetSummary], summary="Fleet KPIs for a bbox and window")
async def fleet_summary(
    _: Viewer, conn: Conn,
    bbox: Annotated[str | None, Query(description="min_lat,min_lon,max_lat,max_lon")] = None,
    window: Literal["1h", "6h", "24h"] = "1h",
) -> Envelope[FleetSummary]:
    box = parse_bbox(bbox)
    secs = window_seconds(window)
    cond, params = _bbox_sql(box, "vp.geom")
    base = f"FROM vessel_positions vp WHERE vp.event_time > now() - make_interval(secs => %s){cond}"
    totals = await fetch_one(conn, f"SELECT count(*) AS n, count(DISTINCT mmsi) AS vessels, max(received_at) AS newest {base}",
                             [secs, *params])
    assert totals is not None
    regions = await fetch_all(conn, f"""SELECT COALESCE(region, 'outside') AS region, count(*) AS positions,
        count(DISTINCT mmsi) AS vessels {base} GROUP BY 1 ORDER BY 2 DESC""", [secs, *params])
    lat_cond, lat_params = _bbox_sql(box, "vl.geom::geography")
    active_sql = f"""FROM vessel_latest vl LEFT JOIN vessels v USING (mmsi)
        WHERE vl.event_time > now() - make_interval(secs => %s){lat_cond}"""
    mean = await fetch_one(conn, f"SELECT avg(vl.sog_knots) AS m {active_sql}", [secs, *lat_params])
    classes = await fetch_all(conn, f"SELECT COALESCE(v.vessel_class, 'unknown') AS c, count(*) AS n {active_sql} "
                                    "GROUP BY 1 ORDER BY 2 DESC", [secs, *lat_params])
    dests = await fetch_all(conn, f"SELECT v.destination, count(*) AS vessels {active_sql} "
                                  "AND v.destination IS NOT NULL GROUP BY 1 ORDER BY 2 DESC LIMIT 10",
                            [secs, *lat_params])
    an_cond, an_params = _bbox_sql(box, "geom")
    anomalies = await fetch_all(conn, f"""SELECT type, count(*) AS n FROM anomalies
        WHERE detected_at > now() - make_interval(secs => %s){an_cond} GROUP BY 1""", [secs, *an_params])
    ing = await fetch_one(conn, "SELECT max(updated_at) > now() - interval '30 seconds' AS fresh FROM ingestion_status")
    status = "unknown" if not ing or ing["fresh"] is None else ("ok" if ing["fresh"] else "stale")
    data = FleetSummary(
        window=window, bbox=list(box) if box else None, active_vessels=totals["vessels"],
        positions=totals["n"], messages_per_min=round(totals["n"] / (secs / 60), 2),
        mean_sog_knots=round(mean["m"], 2) if mean and mean["m"] is not None else None,
        class_breakdown={r["c"]: r["n"] for r in classes},
        anomaly_counts={r["type"]: r["n"] for r in anomalies},
        top_destinations=[dict(r) for r in dests],
        coverage=[RegionCoverage(region=r["region"], positions=r["positions"], vessels=r["vessels"])
                  for r in regions],
        ingestion_status=status,
    )
    return Envelope[FleetSummary](data=data, meta=make_meta(
        "aisstream", totals["newest"], window=window,
        notes=["messages_per_min counts accepted position reports.",
               "Coverage reflects AISStream receiver density, not true traffic."]))


@router.get("/windows", response_model=Envelope[list[WindowMetric]],
            summary="Rolling 5-minute fleet metrics per region (Spark Structured Streaming)")
async def fleet_windows(
    _: Viewer, conn: Conn,
    region: Annotated[str | None, Query(description="region id; omit for all regions")] = None,
    minutes: Annotated[int, Query(ge=1, le=1440, description="how far back to read")] = 60,
) -> Envelope[list[WindowMetric]]:
    rows = await fetch_all(conn, """
        SELECT window_start, window_end, dimensions_json->>'region' AS region,
               max(value) FILTER (WHERE metric_name = 'active_vessels') AS active_vessels,
               max(value) FILTER (WHERE metric_name = 'positions') AS positions,
               max(value) FILTER (WHERE metric_name = 'mean_sog_knots') AS mean_sog_knots
        FROM window_metric
        WHERE window_end > now() - make_interval(mins => %s)
          AND (%s::text IS NULL OR dimensions_json->>'region' = %s)
        GROUP BY 1, 2, 3 ORDER BY 1 DESC, 3""", [minutes, region, region])
    data = [WindowMetric(
        window_start=r["window_start"], window_end=r["window_end"], region=r["region"],
        active_vessels=None if r["active_vessels"] is None else int(r["active_vessels"]),
        positions=None if r["positions"] is None else int(r["positions"]),
        mean_sog_knots=None if r["mean_sog_knots"] is None else round(r["mean_sog_knots"], 2),
    ) for r in rows]
    return Envelope(data=data, meta=make_meta("derived", method="spark.sliding_window.5m_1m",
                                              notes=["Vessel counts are approximate (HyperLogLog)."]))


@router.get("/density", response_model=Envelope[DensityCollection],
            summary="Gridded traffic density (GeoJSON) for heatmaps")
async def fleet_density(
    _: Viewer, conn: Conn,
    bbox: Annotated[str | None, Query(description="min_lat,min_lon,max_lat,max_lon")] = None,
    resolution: Annotated[float, Query(description="cell size in degrees: 0.1, 0.25, 0.5 or 1")] = 0.25,
    window: Literal["1h", "6h", "24h", "7d"] = "24h",
) -> Envelope[DensityCollection]:
    if resolution not in (0.1, 0.25, 0.5, 1.0):
        resolution = min((0.1, 0.25, 0.5, 1.0), key=lambda r: abs(r - resolution))
    box = parse_bbox(bbox)
    secs = window_seconds(window)
    view = "traffic_density_1m" if secs <= 6 * 3600 else "traffic_density_1h"
    where: list[str] = ["bucket > now() - make_interval(secs => %s)"]
    params: list[Any] = [secs]
    if box:
        where.append("cell_lat >= %s AND cell_lat < %s AND cell_lon >= %s AND cell_lon < %s")
        params += [math.floor(box[0] * 10) / 10, box[2], math.floor(box[1] * 10) / 10, box[3]]
    rows = await fetch_all(conn, f"""
        SELECT floor(cell_lat / %s) * %s AS lat0, floor(cell_lon / %s) * %s AS lon0,
               sum(positions)::bigint AS positions,
               sum(mean_sog_knots * positions) / NULLIF(sum(positions) FILTER (WHERE mean_sog_knots IS NOT NULL), 0) AS sog
        FROM {view} WHERE {' AND '.join(where)}
        GROUP BY 1, 2 ORDER BY 3 DESC LIMIT 20000""",
        [resolution, resolution, resolution, resolution, *params])
    feats = []
    for r in rows:
        la, lo, d = float(r["lat0"]), float(r["lon0"]), resolution
        ring = [[lo, la], [lo + d, la], [lo + d, la + d], [lo, la + d], [lo, la]]
        feats.append({"type": "Feature", "geometry": {"type": "Polygon", "coordinates": [ring]},
                      "properties": {"positions": r["positions"],
                                     "mean_sog_knots": round(r["sog"], 2) if r["sog"] is not None else None}})
    data = DensityCollection.model_validate({"type": "FeatureCollection", "resolution_deg": resolution,
                                             "features": feats})
    return Envelope[DensityCollection](data=data, meta=make_meta(
        "derived", method=f"sum of positions per cell from {view} (TimescaleDB continuous aggregate)",
        window=window, notes=["Counts position reports, not distinct vessels."]))
