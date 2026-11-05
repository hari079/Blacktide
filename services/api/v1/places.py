"""``/api/v1/ports`` and ``/api/v1/zones``."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Path, Query

from services.api.v1.auth import Analyst, Viewer
from services.api.v1.common import (
    Envelope,
    Page,
    decode_cursor,
    encode_cursor,
    make_meta,
    parse_bbox,
    window_seconds,
)
from services.api.v1.db import fetch_all, fetch_one, get_conn
from services.api.v1.queries import SUMMARY_SELECT, DBConn, summary_row
from services.api.v1.schemas import (
    Port,
    PortActivity,
    PortVisit,
    VesselSummary,
    Zone,
    ZoneEvent,
    ZoneIn,
)

router = APIRouter(prefix="/api/v1", tags=["ports & zones"])
Conn = Annotated[DBConn, Depends(get_conn)]

PORT_SELECT = """SELECT id, name, country, unlocode, ST_Y(center::geometry) AS lat, ST_X(center::geometry) AS lon,
                        source, source_ref, license FROM ports"""


@router.get("/ports", response_model=Page[Port], summary="Ports (open data, with provenance)")
async def list_ports(
    _: Viewer, conn: Conn,
    bbox: Annotated[str | None, Query(description="min_lat,min_lon,max_lat,max_lon")] = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=2000)] = 200,
    cursor: str | None = None,
) -> Page[Port]:
    where: list[str] = []
    params: list[Any] = []
    box = parse_bbox(bbox)
    if box:
        where.append("center && ST_MakeEnvelope(%s, %s, %s, %s, 4326)::geography")
        params += [box[1], box[0], box[3], box[2]]
    if q:
        where.append("name ILIKE %s")
        params.append(f"%{q}%")
    after = decode_cursor(cursor, 1)
    if after:
        where.append("id > %s")
        params.append(after[0])
    rows = await fetch_all(conn, PORT_SELECT + (" WHERE " + " AND ".join(where) if where else "")
                           + " ORDER BY id LIMIT %s", [*params, limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    return Page[Port](data=[Port(**r) for r in rows],
                      next_cursor=encode_cursor([rows[-1]["id"]]) if more else None,
                      meta=make_meta("static", notes=["Port areas are buffers around open-data port points; "
                                                      "see source_ref for the method."]))


async def _port(conn: DBConn, port_id: int) -> dict[str, Any]:
    row = await fetch_one(conn, PORT_SELECT + " WHERE id = %s", (port_id,))
    if not row:
        raise HTTPException(status_code=404, detail=f"port {port_id} not found")
    return row


@router.get("/ports/{port_id}", response_model=Envelope[Port], summary="One port")
async def get_port(_: Viewer, conn: Conn, port_id: Annotated[int, Path(ge=1)]) -> Envelope[Port]:
    return Envelope[Port](data=Port(**await _port(conn, port_id)), meta=make_meta("static"))


@router.get("/ports/{port_id}/activity", response_model=Envelope[PortActivity],
            summary="Vessels inside now, arrivals/departures, congestion, dwell")
async def port_activity(
    _: Viewer, conn: Conn, port_id: Annotated[int, Path(ge=1)],
    window: Literal["6h", "24h", "7d"] = "24h",
) -> Envelope[PortActivity]:
    port = await _port(conn, port_id)
    secs = window_seconds(window)
    inside = await fetch_all(conn, SUMMARY_SELECT + """
        , ports p WHERE p.id = %s AND ST_Covers(p.geom, vl.geom::geography)
          AND vl.event_time > now() - interval '1 hour' ORDER BY vl.mmsi""", (port_id,))
    visits = await fetch_all(conn, """
        WITH p AS (SELECT geom FROM ports WHERE id = %(id)s),
        pos AS (
            SELECT vp.mmsi, vp.event_time, ST_Covers(p.geom, vp.geom) AS inside
            FROM vessel_positions vp, p
            WHERE vp.event_time > now() - make_interval(secs => %(s)s)
              AND ST_DWithin(vp.geom, p.geom, 20000))
        SELECT pos.mmsi, v.name, v.vessel_class,
               min(event_time) FILTER (WHERE inside) AS first_inside,
               max(event_time) FILTER (WHERE inside) AS last_inside,
               min(event_time) FILTER (WHERE NOT inside) AS first_outside,
               max(event_time) FILTER (WHERE NOT inside) AS last_outside
        FROM pos LEFT JOIN vessels v USING (mmsi)
        GROUP BY pos.mmsi, v.name, v.vessel_class
        HAVING bool_or(inside)
        ORDER BY first_inside DESC LIMIT 1000""", {"id": port_id, "s": secs})
    out: list[PortVisit] = []
    for v in visits:
        arrived = v["first_outside"] is not None and v["first_outside"] < v["first_inside"]
        departed = v["last_outside"] is not None and v["last_outside"] > v["last_inside"]
        out.append(PortVisit(
            mmsi=v["mmsi"], name=v["name"], vessel_class=v["vessel_class"], first_inside=v["first_inside"],
            last_inside=v["last_inside"],
            dwell_min=round((v["last_inside"] - v["first_inside"]).total_seconds() / 60, 1),
            arrival_observed=arrived, departure_observed=departed))
    completed = [x.dwell_min for x in out if x.arrival_observed and x.departure_observed]
    data = PortActivity(
        port=Port(**port), window=window,
        vessels_inside_now=[VesselSummary(**summary_row(r)) for r in inside],
        congestion=sum(1 for r in inside if (r["sog_knots"] if r["sog_knots"] is not None else 99) < 0.5),
        arrivals=sum(x.arrival_observed for x in out), departures=sum(x.departure_observed for x in out),
        visits=out, avg_dwell_min_completed=round(sum(completed) / len(completed), 1) if completed else None,
        method=("Positions within 20 km classified inside/outside the port polygon. A visit spans first..last "
                "inside fix in the window (repeat visits are merged). Arrival/departure counted only when an "
                "outside fix is observed before/after."),
    )
    return Envelope[PortActivity](data=data, meta=make_meta("derived", window=window))


# -- zones --------------------------------------------------------------------------------
ZONE_SELECT = """SELECT id, name, kind, ST_AsGeoJSON(geom)::json AS geometry, alert_rules, source,
                        created_by, created_at FROM zones"""


@router.get("/zones", response_model=Envelope[list[Zone]], summary="Zones and user geofences")
async def list_zones(_: Viewer, conn: Conn,
                     kind: Annotated[list[str] | None, Query()] = None) -> Envelope[list[Zone]]:
    sql, params = ZONE_SELECT, []
    if kind:
        sql += " WHERE kind = ANY(%s)"
        params.append(kind)
    rows = await fetch_all(conn, sql + " ORDER BY id LIMIT 1000", params)
    return Envelope[list[Zone]](data=[Zone(**r) for r in rows], meta=make_meta("static"))


@router.post("/zones", response_model=Envelope[Zone], status_code=201,
             summary="Create a geofence (role analyst; non-user kinds need admin)")
async def create_zone(principal: Analyst, conn: Conn, body: ZoneIn) -> Envelope[Zone]:
    if body.kind != "user" and principal.role != "admin":
        raise HTTPException(status_code=403, detail="only admins can create non-user zones")
    gtype = body.geometry.get("type")
    if gtype not in ("Polygon", "MultiPolygon"):
        raise HTTPException(status_code=422, detail="geometry must be a GeoJSON Polygon or MultiPolygon")
    try:
        row = await fetch_one(conn, """
            WITH g AS (SELECT ST_SetSRID(ST_GeomFromGeoJSON(%s), 4326) AS g)
            INSERT INTO zones (name, kind, geom, alert_rules, source, created_by)
            SELECT %s, %s, ST_Multi(g)::geography, %s, 'user', %s FROM g WHERE ST_IsValid(g)
            RETURNING id""",
            (json.dumps(body.geometry), body.name, body.kind, json.dumps(body.alert_rules), principal.subject))
    except psycopg.Error as exc:
        raise HTTPException(status_code=422, detail="invalid GeoJSON geometry") from exc
    if not row:
        raise HTTPException(status_code=422, detail="geometry is not valid (self-intersection?)")
    await conn.execute("INSERT INTO audit_log (actor, action, entity, entity_id, details) VALUES (%s, %s, %s, %s, %s)",
                       (principal.subject, "zone.create", "zone", str(row["id"]),
                        json.dumps({"name": body.name, "kind": body.kind})))
    created = await fetch_one(conn, ZONE_SELECT + " WHERE id = %s", (row["id"],))
    assert created
    return Envelope[Zone](data=Zone(**created), meta=make_meta("static"))


@router.get("/zones/{zone_id}/events", response_model=Envelope[list[ZoneEvent]],
            summary="Entries and exits derived from consecutive positions")
async def zone_events(
    _: Viewer, conn: Conn, zone_id: Annotated[int, Path(ge=1)],
    window: Literal["1h", "6h", "24h", "7d"] = "24h",
    limit: Annotated[int, Query(ge=1, le=5000)] = 1000,
) -> Envelope[list[ZoneEvent]]:
    if not await fetch_one(conn, "SELECT 1 FROM zones WHERE id = %s", (zone_id,)):
        raise HTTPException(status_code=404, detail=f"zone {zone_id} not found")
    rows = await fetch_all(conn, """
        WITH z AS (SELECT geom FROM zones WHERE id = %(id)s),
        pos AS (
            SELECT vp.mmsi, vp.event_time, vp.lat, vp.lon, vp.sog_knots, vp.cog_degrees, vp.nav_status,
                   ST_Covers(z.geom, vp.geom) AS inside
            FROM vessel_positions vp, z
            WHERE vp.event_time > now() - make_interval(secs => %(s)s) AND NOT vp.is_late
              AND ST_DWithin(vp.geom, z.geom, 20000)),
        t AS (
            SELECT *, lag(inside) OVER w AS prev_inside, lag(event_time) OVER w AS prev_t,
                   lag(lat) OVER w AS prev_lat, lag(lon) OVER w AS prev_lon,
                   lag(sog_knots) OVER w AS prev_sog, lag(cog_degrees) OVER w AS prev_cog,
                   lag(nav_status) OVER w AS prev_nav
            FROM pos WINDOW w AS (PARTITION BY mmsi ORDER BY event_time))
        SELECT * FROM t WHERE prev_inside IS NOT NULL AND inside <> prev_inside
        ORDER BY event_time DESC LIMIT %(l)s""", {"id": zone_id, "s": window_seconds(window), "l": limit})
    events = [ZoneEvent.model_validate(dict(
        mmsi=r["mmsi"], type="entry" if r["inside"] else "exit", t=r["event_time"],
        before={"t": r["prev_t"], "lat": r["prev_lat"], "lon": r["prev_lon"], "sog": r["prev_sog"],
                "cog": r["prev_cog"], "nav_status": r["prev_nav"]},
        after={"t": r["event_time"], "lat": r["lat"], "lon": r["lon"], "sog": r["sog_knots"],
               "cog": r["cog_degrees"], "nav_status": r["nav_status"]},
    )) for r in rows]
    return Envelope[list[ZoneEvent]](data=events, meta=make_meta(
        "derived", window=window,
        method="transition between consecutive fixes (within 20 km of the zone); event time = first fix on the new side"))
