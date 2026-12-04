"""``/api/v1/vessels``: list, profile, track, history, analytics, prediction, comparison."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from itertools import combinations, pairwise
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request

from analytics import encounters as enc
from analytics.predict import PredictionUnavailable, predict
from analytics.service import bucket_for, compute_vessel_analytics, fetch_fixes, r1, store_snapshot
from analytics.trajectory import Fix, analyze, douglas_peucker, downsample
from enrich.photos import resolve_photo
from ingest.shiptypes import decode_nav_status
from models import registry as model_registry
from models import serving
from services.api.v1.auth import Viewer
from services.api.v1.common import (
    Envelope,
    Page,
    decode_cursor,
    encode_cursor,
    make_meta,
    parse_bbox,
    window_seconds,
)
from services.api.v1.config import get_api_settings
from services.api.v1.db import fetch_all, fetch_one, get_conn
from services.api.v1.queries import (
    SUMMARY_SELECT,
    DBConn,
    place_index,
    ports_containing,
    summary_row,
    tidy,
)
from services.api.v1.schemas import (
    Anomaly,
    Comparison,
    PortCallRow,
    PositionRow,
    Prediction,
    StaticHistoryRow,
    TrackFeature,
    VesselAnalytics,
    VesselProfile,
    VesselSummary,
    VoyageRow,
)

router = APIRouter(prefix="/api/v1/vessels", tags=["vessels"])
Conn = Annotated[DBConn, Depends(get_conn)]
MMSI = Annotated[int, Path(ge=100_000_000, le=999_999_999, description="9-digit MMSI")]

SORTS: dict[str, tuple[str, str, str]] = {
    # name -> (sql expression, direction, cursor cast)
    "-last_seen": ("vl.event_time", "DESC", "timestamptz"),
    "last_seen": ("vl.event_time", "ASC", "timestamptz"),
    "mmsi": ("vl.mmsi", "ASC", "integer"),
    "-sog": ("COALESCE(vl.sog_knots, -1)", "DESC", "float8"),
    "sog": ("COALESCE(vl.sog_knots, -1)", "ASC", "float8"),
    "name": ("COALESCE(v.name, '')", "ASC", "text"),
}
LIMITED_NOTE = ("Limited information: only what the vessel broadcasts plus public sources is shown; "
                "identity and position of non-broadcasting vessels are never inferred.")


def _base_url(request: Request) -> str:
    return str(request.base_url).rstrip("/")


async def _exists(conn: DBConn, mmsi: int) -> None:
    if not await fetch_one(conn, "SELECT 1 FROM vessels WHERE mmsi = %s", (mmsi,)):
        raise HTTPException(status_code=404, detail=f"vessel {mmsi} not found")


# -- list ----------------------------------------------------------------------------
@router.get("", response_model=Page[VesselSummary], summary="Vessels (latest position) with filters")
async def list_vessels(
    _: Viewer,
    conn: Conn,
    bbox: Annotated[str | None, Query(description="min_lat,min_lon,max_lat,max_lon")] = None,
    type: Annotated[list[int] | None, Query(description="AIS ship type codes")] = None,  # noqa: A002
    class_: Annotated[list[str] | None, Query(alias="class", description="vessel classes")] = None,
    flag: Annotated[list[str] | None, Query(description="ISO 3166 alpha-2 flags")] = None,
    min_sog: float | None = None,
    max_sog: float | None = None,
    nav_status: Annotated[list[int] | None, Query()] = None,
    seen_within_minutes: Annotated[int | None, Query(ge=1, le=60 * 24 * 30)] = 60,
    q: Annotated[str | None, Query(max_length=100, description="name / MMSI / IMO")] = None,
    has_anomaly: bool | None = None,
    sort: Annotated[Literal["-last_seen", "last_seen", "mmsi", "-sog", "sog", "name"], Query()] = "-last_seen",
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    cursor: str | None = None,
) -> Page[VesselSummary]:
    where: list[str] = []
    params: list[Any] = []
    box = parse_bbox(bbox)
    if box:
        where.append("vl.geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)")
        params += [box[1], box[0], box[3], box[2]]
    if type:
        where.append("v.ship_type_code = ANY(%s)")
        params.append(type)
    if class_:
        where.append("v.vessel_class = ANY(%s)")
        params.append(class_)
    if flag:
        where.append("v.flag_iso2 = ANY(%s)")
        params.append([f.upper() for f in flag])
    if min_sog is not None:
        where.append("vl.sog_knots >= %s")
        params.append(min_sog)
    if max_sog is not None:
        where.append("vl.sog_knots <= %s")
        params.append(max_sog)
    if nav_status:
        where.append("vl.nav_status = ANY(%s)")
        params.append(nav_status)
    if seen_within_minutes:
        where.append("vl.event_time > now() - make_interval(mins => %s)")
        params.append(seen_within_minutes)
    if q:
        if q.isdigit():
            where.append("(vl.mmsi = %s OR v.imo = %s)")
            params += [int(q), int(q)]
        else:
            where.append("v.name ILIKE %s")
            params.append(f"%{q}%")
    if has_anomaly is not None:
        where.append(("" if has_anomaly else "NOT ")
                     + "EXISTS (SELECT 1 FROM anomalies a WHERE a.mmsi = vl.mmsi AND a.status = 'open')")
    expr, direction, cast = SORTS[sort]
    after = decode_cursor(cursor, 2)
    if after:
        op = "<" if direction == "DESC" else ">"
        where.append(f"({expr}, vl.mmsi) {op} (%s::{cast}, %s)")
        params += after
    sql = SUMMARY_SELECT + (" WHERE " + " AND ".join(where) if where else "") + \
        f" ORDER BY {expr} {direction}, vl.mmsi {direction} LIMIT %s"
    params.append(limit + 1)
    rows = await fetch_all(conn, sql, params)
    more = len(rows) > limit
    rows = rows[:limit]
    next_cursor = None
    if more:
        last = rows[-1]
        key = {"-last_seen": last["event_time"], "last_seen": last["event_time"], "mmsi": last["mmsi"],
               "-sog": last["sog_knots"] if last["sog_knots"] is not None else -1,
               "sog": last["sog_knots"] if last["sog_knots"] is not None else -1,
               "name": last["name"] or ""}[sort]
        next_cursor = encode_cursor([key, last["mmsi"]])
    newest = max((r["received_at"] for r in rows if r["received_at"]), default=None)
    return Page[VesselSummary](data=[VesselSummary(**summary_row(r)) for r in rows],
                               next_cursor=next_cursor, meta=make_meta("aisstream", newest))


# -- compare (declared before /{mmsi}) ------------------------------------------------------
def _track_feature(mmsi: int, fixes: list[Fix], start: datetime, end: datetime,
                   tolerance_m: float | None, max_points: int) -> TrackFeature:
    idx = douglas_peucker(fixes, tolerance_m) if tolerance_m else list(range(len(fixes)))
    idx = downsample(idx, max_points)
    pts = [fixes[i] for i in idx]
    # Longest silence inside each drawn segment, measured on the real fixes (not the simplified ones), so the
    # map can show where the path between two reports is unknown.
    gaps: list[float | None] = [None] + [
        max((fixes[j].t - fixes[j - 1].t).total_seconds() for j in range(a + 1, b + 1)) for a, b in pairwise(idx)]
    geometry = ({"type": "LineString", "coordinates": [[round(p.lon, 6), round(p.lat, 6)] for p in pts]}
                if len(pts) >= 2 else None)
    return TrackFeature.model_validate({
        "type": "Feature", "geometry": geometry,
        "properties": {
            "mmsi": mmsi, "start": start, "end": end, "original_points": len(fixes),
            "returned_points": len(pts), "simplified": bool(tolerance_m) or len(pts) < len(fixes),
            "tolerance_m": tolerance_m,
            "points": [{"t": p.t, "sog": p.sog, "cog": p.cog, "suspect_jump": p.suspect_jump, "gap_before_s": g}
                       for p, g in zip(pts, gaps, strict=True)],
        },
    })


@router.get("/compare", response_model=Envelope[Comparison],
            summary="Side-by-side metrics, tracks, speed series and closest-approach analysis")
async def compare(
    _: Viewer,
    conn: Conn,
    mmsi: Annotated[list[int], Query(min_length=2, max_length=5, description="2-5 MMSIs")],
    window: Literal["1h", "6h", "24h", "7d"] = "24h",
) -> Envelope[Comparison]:
    if len(set(mmsi)) != len(mmsi):
        raise HTTPException(status_code=422, detail="duplicate mmsi")
    end = datetime.now(UTC)
    span = window_seconds(window)
    start = end - timedelta(seconds=span)
    step_s = 60 if span <= 86_400 else 600
    info = {r["mmsi"]: r for r in await fetch_all(conn, """
        SELECT v.mmsi, v.name, v.vessel_class, v.flag_iso2, vl.event_time, vl.lat, vl.lon,
               vl.sog_knots, vl.cog_degrees
        FROM vessels v LEFT JOIN vessel_latest vl USING (mmsi) WHERE v.mmsi = ANY(%s)""", (mmsi,))}
    missing = [m for m in mmsi if m not in info]
    if missing:
        raise HTTPException(status_code=404, detail=f"unknown mmsi: {missing}")

    fixes = {m: await fetch_fixes(conn, m, start, end, bucket_for(span)) for m in mmsi}
    vessels = []
    for m in mmsi:
        f = fixes[m]
        metrics = analyze(f, start, end) if f else None
        vessels.append({
            "mmsi": m, "name": info[m]["name"], "vessel_class": info[m]["vessel_class"],
            "flag_iso2": info[m]["flag_iso2"], "fixes": len(f),
            "distance_nm": metrics["distance_nm"] if metrics else None,
            "avg_speed_knots": metrics["avg_speed_knots"] if metrics else None,
            "max_speed_knots": metrics["max_speed_knots"] if metrics else None,
            "completeness_score": metrics["data_completeness"]["score"] if metrics else None,
            "track": _track_feature(m, f, start, end, 25.0, 2000),
        })

    times: list[datetime] = []
    t = start.replace(microsecond=0)
    while t <= end:
        times.append(t)
        t += timedelta(seconds=step_s)
    series: dict[str, list[float | None]] = {}
    for m in mmsi:
        res = enc.resample(fixes[m], times[0], times[-1], step_s)
        series[str(m)] = [None if r is None or r.sog is None else round(r.sog, 2) for r in res]

    pairs = []
    for a, b in combinations(mmsi, 2):
        result = enc.pair_analysis(fixes[a], fixes[b], times[0], times[-1], step_s=step_s)
        for key in ("encounters", "rendezvous"):
            evs = result[key]
            ports = await ports_containing(conn, [(e["evidence"]["a"]["lat"], e["evidence"]["a"]["lon"]) for e in evs])
            for e, p in zip(evs, ports, strict=True):
                e["in_port"] = p
        # Ship-to-ship rendezvous is defined as outside port areas.
        result["rendezvous"] = [r for r in result["rendezvous"] if r["in_port"] is None]
        la, lb = info[a], info[b]
        cpa = None
        if la["event_time"] and lb["event_time"]:
            cpa = enc.cpa_tcpa(
                Fix(t=la["event_time"], lat=la["lat"], lon=la["lon"], sog=la["sog_knots"], cog=la["cog_degrees"]),
                Fix(t=lb["event_time"], lat=lb["lat"], lon=lb["lon"], sog=lb["sog_knots"], cog=lb["cog_degrees"]),
            )
        pairs.append({"a": a, "b": b, "cpa_now": cpa, **result})

    data = Comparison.model_validate({
        "window": window, "window_start": start, "window_end": end, "vessels": vessels,
        "speed": {"start": times[0], "step_s": step_s, "times": times, "series": series},
        "pairs": pairs,
    })
    newest = max((info[m]["event_time"] for m in mmsi if info[m]["event_time"]), default=None)
    notes = ["Gaps in AIS reception appear as null speed samples; they are not interpolated."]
    if span > 86_400:
        notes.append("7d window uses one fix per minute.")
    return Envelope[Comparison](data=data, meta=make_meta("derived", newest, method=enc.METHOD,
                                                          window=window, notes=notes))


# -- profile -------------------------------------------------------------------------
_STATIC_FIELDS = ("name", "call_sign", "ship_type_code", "length_m", "beam_m", "draught_m", "destination")


@router.get("/{mmsi}", response_model=Envelope[VesselProfile], summary="Full vessel profile")
async def vessel_profile(_: Viewer, conn: Conn, request: Request, mmsi: MMSI) -> Envelope[VesselProfile]:
    row = await fetch_one(conn, """
        SELECT v.*, vl.lat, vl.lon, vl.event_time, vl.received_at, vl.region, vl.suspect_jump AS vl_jump,
               vl.msg_type, vl.sog_knots, vl.cog_degrees, vl.heading_degrees, vl.rot_deg_min,
               vl.nav_status,
               p.url AS photo_url, p.thumbnail_url AS photo_thumbnail_url, p.source AS photo_source,
               p.license AS photo_license, p.attribution AS photo_attribution,
               p.verified AS photo_verified, p.provider_ref AS photo_provider_ref,
               p.cache_path AS photo_cache_path
        FROM vessels v
        LEFT JOIN vessel_latest vl USING (mmsi)
        LEFT JOIN vessel_photos p ON p.id = v.photo_id
        WHERE v.mmsi = %s""", (mmsi,))
    if not row:
        raise HTTPException(status_code=404, detail=f"vessel {mmsi} not found")
    stats = await fetch_one(conn, """
        WITH f AS (
            SELECT event_time, suspect_jump,
                   extract(epoch FROM event_time - lag(event_time) OVER (ORDER BY event_time)) AS dt
            FROM vessel_positions WHERE mmsi = %s AND event_time > now() - interval '24 hours')
        SELECT count(*) AS n, percentile_cont(0.5) WITHIN GROUP (ORDER BY dt) AS median_dt,
               count(*) FILTER (WHERE suspect_jump) AS jumps FROM f""", (mmsi,))
    anomalies = await fetch_all(conn, """
        SELECT id, type, severity, detected_at FROM anomalies
        WHERE mmsi = %s AND status = 'open' ORDER BY detected_at DESC LIMIT 5""", (mmsi,))
    assert stats is not None
    risk_row = await fetch_one(conn, "SELECT risk_score, level, computed_at FROM risk_scores WHERE mmsi = %s",
                               (mmsi,))
    order = ["info", "low", "medium", "high", "critical"]
    max_sev = max((a["severity"] for a in anomalies), key=order.index, default=None)

    expect_imo = row["station_kind"] == "ship" and row["vessel_class"] not in ("pleasure", "fishing", None)
    fields = list(_STATIC_FIELDS) + (["imo"] if expect_imo else [])
    missing = [f for f in fields if row.get(f) is None]
    static_score = 1 - len(missing) / len(fields)
    median_dt = stats["median_dt"]
    reporting = 0.0 if median_dt is None else max(0.0, min(1.0, (1800 - median_dt) / (1800 - 60)))
    score = round(0.5 * static_score + 0.5 * reporting, 3)

    pos = None
    kin = None
    if row["event_time"] is not None:
        pos = {"lat": row["lat"], "lon": row["lon"], "event_time": row["event_time"],
               "received_at": row["received_at"], "region": row["region"], "suspect_jump": row["vl_jump"],
               "msg_type": row["msg_type"]}
        kin = {"sog_knots": r1(row["sog_knots"]), "cog_degrees": r1(row["cog_degrees"]),
               "heading_degrees": row["heading_degrees"], "rot_deg_min": r1(row["rot_deg_min"]),
               "nav_status": row["nav_status"], "nav_status_label": decode_nav_status(row["nav_status"])}
    settings = get_api_settings()
    profile = VesselProfile.model_validate({
        "identity": {
            "mmsi": mmsi, "imo": row["imo"], "name": row["name"], "call_sign": row["call_sign"],
            "flag": {"iso2": row["flag_iso2"], "country": row["flag_country"], "mid": row["flag_mid"]},
            "ship_type_code": row["ship_type_code"], "ship_type_label": row["ship_type_label"],
            "vessel_class": row["vessel_class"], "station_kind": row["station_kind"],
        },
        "dimensions": {"length_m": row["length_m"], "beam_m": row["beam_m"], "draught_m": row["draught_m"],
                       "to_bow_m": row["dim_a"], "to_stern_m": row["dim_b"], "to_port_m": row["dim_c"],
                       "to_starboard_m": row["dim_d"]},
        "position": pos, "kinematics": kin,
        "voyage": {"destination": row["destination"], "eta": row["eta"]},
        "first_seen": row["first_seen"], "last_seen": row["last_seen"],
        "static_updated_at": row["static_updated_at"],
        "photo": resolve_photo(row, settings.photos_dir, _base_url(request)),
        "information_level": row["information_level"],
        "public_info": row["public_info"],
        "risk": {
            "status": "computed" if risk_row else "not_computed",
            "risk_score": round(float(risk_row["risk_score"]), 4) if risk_row else None,
            "level": risk_row["level"] if risk_row else None,
            "open_anomalies": len(anomalies), "max_open_severity": max_sev,
            "recent_anomalies": anomalies,
            "note": (f"Fused rule + model score computed {risk_row['computed_at'].isoformat()}; "
                     "contributions at GET /vessels/{mmsi}/risk") if risk_row else
                    "Not scored yet (only vessels seen in the last 15 minutes are scored).",
        },
        "data_quality": {
            "score": score,
            "method": "0.5*static completeness (" + ",".join(fields) + ") + 0.5*reporting regularity "
                      "(1 at median interval <= 60 s, 0 at >= 30 min), last 24 h",
            "missing_static_fields": missing, "fixes_last_24h": stats["n"],
            "median_interval_s": round(median_dt, 1) if median_dt is not None else None,
            "suspect_jumps_last_24h": stats["jumps"],
        },
    })
    notes = [LIMITED_NOTE] if row["information_level"] == "limited" else []
    if profile.photo.is_placeholder:
        notes.append("Photo is an illustrative silhouette, not this vessel.")
    return Envelope[VesselProfile](data=profile, meta=make_meta("aisstream", row["received_at"], notes=notes))


# -- track / history -----------------------------------------------------------------------
def _range(start: datetime | None, end: datetime | None, default_h: int, max_days: int) -> tuple[datetime, datetime]:
    end = end or datetime.now(UTC)
    start = start or end - timedelta(hours=default_h)
    if start >= end:
        raise HTTPException(status_code=422, detail="`from` must be before `to`")
    if end - start > timedelta(days=max_days):
        raise HTTPException(status_code=422, detail=f"range limited to {max_days} days")
    return start, end


@router.get("/{mmsi}/track", response_model=Envelope[TrackFeature],
            summary="Track as GeoJSON LineString with per-point time/SOG/COG")
async def track(
    _: Viewer, conn: Conn, mmsi: MMSI,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    simplify: Annotated[bool, Query(description="Douglas-Peucker simplification")] = True,
    tolerance_m: Annotated[float, Query(ge=1, le=5000)] = 25.0,
    max_points: Annotated[int, Query(ge=2, le=10_000)] = 2000,
) -> Envelope[TrackFeature]:
    await _exists(conn, mmsi)
    start, end = _range(from_, to, 24, 30)
    bucket = 30 if end - start > timedelta(days=2) else None
    fixes = await fetch_fixes(conn, mmsi, start, end, bucket)
    feature = _track_feature(mmsi, fixes, start, end, tolerance_m if simplify else None, max_points)
    notes = ["Long range: pre-thinned to one fix per 30 s."] if bucket else []
    return Envelope[TrackFeature](data=feature, meta=make_meta(
        "aisstream", fixes[-1].t if fixes else None,
        method="douglas_peucker" if simplify else None, notes=notes))


@router.get("/{mmsi}/history", response_model=Page[PositionRow], summary="Raw positions (newest first)")
async def history(
    _: Viewer, conn: Conn, mmsi: MMSI,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=5000)] = 500,
    cursor: str | None = None,
) -> Page[PositionRow]:
    await _exists(conn, mmsi)
    start, end = _range(from_, to, 24, 365)
    after = decode_cursor(cursor, 3)
    cond = "AND (event_time, lat, lon) < (%s::timestamptz, %s::float8, %s::float8)" if after else ""
    rows = await fetch_all(conn, f"""
        SELECT event_time, received_at, lat, lon, sog_knots, cog_degrees, heading_degrees, rot_deg_min,
               nav_status, msg_type, suspect_jump, implied_speed_knots, is_late, region, source
        FROM vessel_positions
        WHERE mmsi = %s AND event_time >= %s AND event_time < %s {cond}
        ORDER BY event_time DESC, lat DESC, lon DESC LIMIT %s""",
        [mmsi, start, end, *(after or []), limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    nxt = encode_cursor([rows[-1]["event_time"], rows[-1]["lat"], rows[-1]["lon"]]) if more else None
    return Page[PositionRow](data=[PositionRow(**tidy(r)) for r in rows], next_cursor=nxt,
                             meta=make_meta("aisstream", rows[0]["received_at"] if rows else None))


@router.get("/{mmsi}/static-history", response_model=Envelope[list[StaticHistoryRow]],
            summary="Changes in broadcast static/voyage data (name, destination, ...)")
async def static_history(_: Viewer, conn: Conn, mmsi: MMSI,
                         limit: Annotated[int, Query(ge=1, le=1000)] = 200) -> Envelope[list[StaticHistoryRow]]:
    await _exists(conn, mmsi)
    rows = await fetch_all(conn, """
        SELECT observed_at, received_at, msg_type, name, call_sign, imo, ship_type_code, length_m, beam_m,
               draught_m, destination, eta, source
        FROM vessel_static_history WHERE mmsi = %s ORDER BY observed_at ASC""", (mmsi,))
    fields = ("name", "call_sign", "imo", "ship_type_code", "length_m", "beam_m", "draught_m", "destination", "eta")
    prev: dict[str, dict[str, Any]] = {}
    out = []
    for r in rows:
        p = prev.get(r["msg_type"])
        changed = [f for f in fields if p is not None and p[f] != r[f]]
        out.append(StaticHistoryRow(**r, changed_fields=changed))
        prev[r["msg_type"]] = r
    out = list(reversed(out))[:limit]
    return Envelope[list[StaticHistoryRow]](data=out, meta=make_meta(
        "aisstream", out[0].received_at if out else None,
        notes=["A row is stored only when the broadcast content changes."]))


# -- analytics ------------------------------------------------------------------------------
@router.get("/{mmsi}/analytics", response_model=Envelope[VesselAnalytics],
            summary="Route analytics with evidence (distance, speeds, stops, gaps, port calls, ...)")
async def vessel_analytics(
    _: Viewer, conn: Conn, mmsi: MMSI,
    window: Literal["1h", "6h", "24h", "7d", "30d"] = "24h",
    refresh: Annotated[bool, Query(description="ignore the 5-minute cache")] = False,
) -> Envelope[VesselAnalytics]:
    await _exists(conn, mmsi)
    if not refresh:
        cached = await fetch_one(conn, """
            SELECT metrics, computed_at FROM analytics_snapshots
            WHERE mmsi = %s AND "window" = %s AND computed_at > now() - interval '5 minutes'""",
            (mmsi, window))
        if cached:
            data = VesselAnalytics.model_validate(cached["metrics"])
            return Envelope[VesselAnalytics](data=data, meta=make_meta(
                "derived", data.last_fix.t if data.last_fix else None, method=data.method, window=window,
                notes=[f"cached result computed at {cached['computed_at'].isoformat()}"]))

    # Same computation as the analytics worker (which keeps 24 h snapshots of active vessels fresh,
    # so this path is normally a cache hit).
    payload, _voyages = await compute_vessel_analytics(conn, mmsi, window, await place_index(conn))
    data = VesselAnalytics.model_validate(payload)
    await store_snapshot(conn, mmsi, window, data.model_dump(mode="json", by_alias=True), data.method)
    notes = ["AIS gaps reflect missing reception; AISStream terrestrial coverage is uneven, so a gap is "
             "not by itself evidence of a transponder being switched off. Anomalies (GET /anomalies) only "
             "flag gaps after coverage and boundary checks."]
    if data.data_completeness.fixes == 0:
        notes.append("No positions in this window.")
    if not await fetch_one(conn, "SELECT 1 FROM ports LIMIT 1"):
        notes.append("No port polygons loaded: port calls cannot be derived (run enrich.seed_ports).")
    return Envelope[VesselAnalytics](data=data, meta=make_meta(
        "derived", data.last_fix.t if data.last_fix else None, method=data.method, window=window, notes=notes))


@router.get("/{mmsi}/voyages", response_model=Envelope[list[VoyageRow]],
            summary="Voyages between port calls (computed by the analytics worker)")
async def vessel_voyages(_: Viewer, conn: Conn, mmsi: MMSI,
                         limit: Annotated[int, Query(ge=1, le=500)] = 100) -> Envelope[list[VoyageRow]]:
    await _exists(conn, mmsi)
    rows = await fetch_all(conn, """
        SELECT v.id, v.start_time, v.end_time, v.distance_nm, v.duration_min, v.avg_sog_knots, v.max_sog_knots,
               v.fixes, v.started_by, v.ended_by, v.complete, v.method, v.computed_at,
               CASE WHEN o.id IS NULL THEN NULL ELSE json_build_object('id', o.id, 'name', o.name, 'country', o.country) END AS origin_port,
               CASE WHEN d.id IS NULL THEN NULL ELSE json_build_object('id', d.id, 'name', d.name, 'country', d.country) END AS destination_port
        FROM voyages v LEFT JOIN ports o ON o.id = v.origin_port_id LEFT JOIN ports d ON d.id = v.destination_port_id
        WHERE v.mmsi = %s ORDER BY v.start_time DESC LIMIT %s""", (mmsi, limit))
    return Envelope[list[VoyageRow]](data=[VoyageRow(**tidy(r)) for r in rows], meta=make_meta(
        "derived", method="aquatrace.segmentation.v1",
        notes=["A voyage is movement between port calls (or split by > 6 h silence); "
               "complete=false when it starts/ends at a gap or the observation window."]))


@router.get("/{mmsi}/port-calls", response_model=Envelope[list[PortCallRow]],
            summary="Port calls (stops inside port areas) computed by the analytics worker")
async def vessel_port_calls(_: Viewer, conn: Conn, mmsi: MMSI,
                            limit: Annotated[int, Query(ge=1, le=500)] = 100) -> Envelope[list[PortCallRow]]:
    await _exists(conn, mmsi)
    rows = await fetch_all(conn, """
        SELECT c.id, c.arrival, c.departure, c.dwell_minutes AS dwell_min, c.kind, c.method,
               json_build_object('id', p.id, 'name', p.name, 'country', p.country) AS port
        FROM port_calls c JOIN ports p ON p.id = c.port_id
        WHERE c.mmsi = %s ORDER BY c.arrival DESC LIMIT %s""", (mmsi, limit))
    return Envelope[list[PortCallRow]](data=[PortCallRow(**r) for r in rows], meta=make_meta("derived"))


def _best_promoted_predictor() -> str | None:
    """Promoted predictor with the lowest test FDE@30 (from its model card)."""
    best: tuple[float, str] | None = None
    for method, name in (("kalman", "trajectory_kalman"), ("lstm", "trajectory_lstm"),
                         ("transformer", "trajectory_transformer")):
        v = model_registry.promoted_version(name)
        if v is None:
            continue
        fde = model_registry.load_card(name, v).metrics["model"]["fde_30min_nm"]
        if best is None or fde < best[0]:
            best = (fde, method)
    return best[1] if best else None


@router.get("/{mmsi}/predict", response_model=Envelope[Prediction],
            summary="Predicted track with uncertainty cone (dead reckoning, Kalman, LSTM or Transformer)")
async def vessel_predict(
    _: Viewer, conn: Conn, mmsi: MMSI,
    horizon_minutes: Annotated[int, Query(ge=5, le=360)] = 60,
    step_minutes: Annotated[int, Query(ge=1, le=60)] = 5,
    method: Annotated[Literal["auto", "dead_reckoning", "kalman", "lstm", "transformer"], Query(
        description="auto = promoted model with the best test error, else dead reckoning")] = "auto",
) -> Envelope[Prediction]:
    await _exists(conn, mmsi)
    fallback_note: str | None = None
    chosen = _best_promoted_predictor() if method == "auto" else (None if method == "dead_reckoning" else method)
    if chosen is not None:
        win, reason = await serving.live_window(conn, get_api_settings().database_url, mmsi)
        ml = serving.predict_ml(win, chosen) if win is not None else None
        if ml is not None and horizon_minutes >= 5:
            pts = [pt for pt in ml["points"] if pt["minutes_ahead"] <= horizon_minutes] or ml["points"][:1]
            data = Prediction.model_validate({
                "mmsi": mmsi, "available": True, "method": f"{ml['method']}@{ml['version']}",
                "uncertainty_model": ml["uncertainty_model"], "from_fix": {
                    "t": win.last["t"], "lat": win.last["lat"], "lon": win.last["lon"],  # type: ignore[union-attr]
                    "sog": win.last["sog"], "cog": win.last["cog"]},  # type: ignore[union-attr]
                "fix_age_min": None, "assumptions": {"dead_reckoning_disagreement_nm": ml["dead_reckoning_disagreement_nm"]},
                "points": pts, "cone": None})
            return Envelope[Prediction](data=data, meta=make_meta(
                "derived", method=data.method,
                notes=["Points at the model horizons (5/15/30/60 min); radius_nm is the calibrated p90 error.",
                       "See GET /api/v1/models/" + ml["method"] + " for test error vs baselines."]))
        if method != "auto":
            fallback_note = (f"{chosen} unavailable ({reason or 'model not promoted or kinematics missing'}); "
                             "fell back to dead reckoning")
        else:
            fallback_note = f"no servable ML predictor ({reason or 'kinematics missing'}); used dead reckoning"
    row = await fetch_one(conn, """
        SELECT event_time, lat, lon, sog_knots, cog_degrees, heading_degrees, nav_status, rot_deg_min
        FROM vessel_latest WHERE mmsi = %s""", (mmsi,))
    if not row:
        data = Prediction(mmsi=mmsi, available=False, reason="no position received for this vessel")
        return Envelope[Prediction](data=data, meta=make_meta("derived"))
    last = Fix(t=row["event_time"], lat=row["lat"], lon=row["lon"], sog=r1(row["sog_knots"]),
               cog=r1(row["cog_degrees"]), heading=row["heading_degrees"], nav_status=row["nav_status"])
    try:
        result = predict(last, horizon_minutes, step_minutes, rot_deg_min=r1(row["rot_deg_min"]))
    except PredictionUnavailable as exc:
        data = Prediction(mmsi=mmsi, available=False, reason=str(exc))
        return Envelope[Prediction](data=data, meta=make_meta("derived", row["event_time"]))
    data = Prediction.model_validate({"mmsi": mmsi, "available": True, **result})
    notes = ["Dead reckoning: uncertainty radius is a heuristic (use method=kalman|lstm|transformer for "
             "calibrated radii)."]
    if fallback_note:
        notes.insert(0, fallback_note)
    return Envelope[Prediction](data=data, meta=make_meta(
        "derived", row["event_time"], method=result["method"], notes=notes))


@router.get("/{mmsi}/anomalies", response_model=Envelope[list[Anomaly]], summary="Anomalies for one vessel")
async def vessel_anomalies(_: Viewer, conn: Conn, mmsi: MMSI,
                           limit: Annotated[int, Query(ge=1, le=500)] = 100) -> Envelope[list[Anomaly]]:
    await _exists(conn, mmsi)
    rows = await fetch_all(conn, """
        SELECT id, mmsi, type, severity, score, detected_at, window_start, window_end,
               ST_Y(geom::geometry) AS lat, ST_X(geom::geometry) AS lon, evidence, method, status, source
        FROM anomalies WHERE mmsi = %s ORDER BY detected_at DESC LIMIT %s""", (mmsi, limit))
    return Envelope[list[Anomaly]](data=[Anomaly(**r) for r in rows], meta=make_meta(
        "derived", notes=[] if rows else ["Automated anomaly detection is added in Phase 6."]))
