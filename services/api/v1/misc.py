"""``/api/v1`` anomalies feed, search, investigations (planned) and static assets."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from analytics.baselines import MIN_SAMPLE
from enrich.photos import SILHOUETTE_DIR, SILHOUETTES
from services.api.v1.auth import Analyst, Viewer
from services.api.v1.common import (
    Envelope,
    Page,
    decode_cursor,
    encode_cursor,
    make_meta,
    parse_bbox,
)
from services.api.v1.config import get_api_settings
from services.api.v1.db import fetch_all, fetch_one, get_conn
from services.api.v1.queries import DBConn
from services.api.v1.schemas import AnalyticsStatus, Anomaly, AnomalyStatusIn, Baseline, SearchHit

router = APIRouter(prefix="/api/v1", tags=["anomalies & search"])
assets = APIRouter(prefix="/api/v1/assets", tags=["assets"])
Conn = Annotated[DBConn, Depends(get_conn)]

ANOMALY_SELECT = """SELECT id, mmsi, type, severity, score, detected_at, window_start, window_end,
       ST_Y(geom::geometry) AS lat, ST_X(geom::geometry) AS lon, evidence, method, status, source,
       status_note, status_by, status_at
FROM anomalies"""


@router.get("/anomalies", response_model=Page[Anomaly], summary="Global anomaly feed (with evidence)")
async def anomalies(
    _: Viewer, conn: Conn,
    type: Annotated[list[str] | None, Query()] = None,  # noqa: A002
    severity: Annotated[list[str] | None, Query()] = None,
    status: Annotated[list[str] | None, Query()] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    bbox: Annotated[str | None, Query(description="min_lat,min_lon,max_lat,max_lon")] = None,
    mmsi: int | None = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 100,
    cursor: str | None = None,
) -> Page[Anomaly]:
    where: list[str] = []
    params: list[Any] = []
    for col, val in (("type", type), ("severity", severity), ("status", status)):
        if val:
            where.append(f"{col} = ANY(%s)")
            params.append(val)
    if since:
        where.append("detected_at >= %s")
        params.append(since)
    if until:
        where.append("detected_at < %s")
        params.append(until)
    if mmsi:
        where.append("mmsi = %s")
        params.append(mmsi)
    box = parse_bbox(bbox)
    if box:
        where.append("geom && ST_MakeEnvelope(%s, %s, %s, %s, 4326)::geography")
        params += [box[1], box[0], box[3], box[2]]
    after = decode_cursor(cursor, 2)
    if after:
        where.append("(detected_at, id) < (%s::timestamptz, %s)")
        params += after
    rows = await fetch_all(conn, ANOMALY_SELECT + (" WHERE " + " AND ".join(where) if where else "")
                           + " ORDER BY detected_at DESC, id DESC LIMIT %s", [*params, limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    nxt = encode_cursor([rows[-1]["detected_at"], rows[-1]["id"]]) if more else None
    notes = [] if rows else ["No anomalies stored yet: automated detection is added in Phase 6."]
    return Page[Anomaly](data=[Anomaly(**r) for r in rows], next_cursor=nxt, meta=make_meta("derived", notes=notes))


@router.get("/anomalies/{anomaly_id}", response_model=Envelope[Anomaly], summary="One anomaly with full evidence")
async def anomaly(_: Viewer, conn: Conn, anomaly_id: int) -> Envelope[Anomaly]:
    row = await fetch_one(conn, ANOMALY_SELECT + " WHERE id = %s", (anomaly_id,))
    if not row:
        raise HTTPException(status_code=404, detail=f"anomaly {anomaly_id} not found")
    return Envelope[Anomaly](data=Anomaly(**row), meta=make_meta("derived", method=row["method"]))


class ExplainFact(BaseModel):
    id: str
    text: str


class AnomalyExplanation(BaseModel):
    facts: list[ExplainFact] = Field(description="the evidence as plain numbered facts, built by code")
    status: str = Field(description="grounded | withheld | unavailable")
    text: str | None = Field(description="the LLM explanation with [F1] citations; null unless grounded")
    cited: list[str] = []
    reason: str
    model: str | None = None
    ms: int | None = None


@router.get("/anomalies/{anomaly_id}/explain", response_model=Envelope[AnomalyExplanation],
            summary="Plain-language explanation of a finding: evidence facts, explained by the local LLM")
async def explain_anomaly(_: Viewer, conn: Conn, anomaly_id: int) -> Envelope[AnomalyExplanation]:
    from investigation.explain_anomaly import explain

    row = await fetch_one(conn, ANOMALY_SELECT + " WHERE id = %s", (anomaly_id,))
    if not row:
        raise HTTPException(status_code=404, detail=f"anomaly {anomaly_id} not found")
    vessel = await fetch_one(conn, "SELECT name, vessel_class FROM vessels WHERE mmsi = %s", (row["mmsi"],))
    out = await explain(row, vessel)
    return Envelope[AnomalyExplanation](data=AnomalyExplanation(**out), meta=make_meta(
        "derived", method="facts from the stored evidence; wording by the local LLM, grounding-checked",
        notes=[out["reason"]]))


@router.get("/search", response_model=Envelope[list[SearchHit]],
            summary="Search vessels (name, MMSI, IMO, call sign, destination) and ports")
async def search(
    _: Viewer, conn: Conn,
    q: Annotated[str, Query(min_length=2, max_length=100)],
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Envelope[list[SearchHit]]:
    q = q.strip()
    hits: list[SearchHit] = []
    if q.isdigit():
        rows = await fetch_all(conn, """
            SELECT mmsi, name, imo, vessel_class, last_seen FROM vessels
            WHERE mmsi = %(n)s OR imo = %(n)s OR mmsi::text LIKE %(p)s ORDER BY last_seen DESC LIMIT %(l)s""",
            {"n": int(q) if len(q) <= 9 else -1, "p": f"{q}%", "l": limit})
        for r in rows:
            field = "imo" if r["imo"] == int(q) else "mmsi"
            exact = str(r[field]) == q
            hits.append(SearchHit(kind="vessel", id=r["mmsi"], label=r["name"] or str(r["mmsi"]),
                                  matched_field=field, matched_value=str(r[field]),
                                  score=1.0 if exact else 0.6, last_seen=r["last_seen"],
                                  vessel_class=r["vessel_class"]))
    else:
        rows = await fetch_all(conn, """
            WITH c AS (
                SELECT mmsi, name, call_sign, destination, vessel_class, last_seen,
                       similarity(COALESCE(name, ''), %(q)s) AS s_name,
                       similarity(COALESCE(call_sign, ''), %(q)s) AS s_cs,
                       similarity(COALESCE(destination, ''), %(q)s) AS s_dest
                FROM vessels
                WHERE name ILIKE %(like)s OR call_sign ILIKE %(like)s OR destination ILIKE %(like)s
                   OR name %% %(q)s)
            SELECT *, GREATEST(s_name, s_cs, s_dest * 0.8) AS score FROM c
            ORDER BY (name ILIKE %(prefix)s) DESC, score DESC, last_seen DESC LIMIT %(l)s""",
            {"q": q.upper(), "like": f"%{q}%", "prefix": f"{q}%", "l": limit})
        for r in rows:
            field, value = max((("name", r["s_name"], r["name"]), ("call_sign", r["s_cs"], r["call_sign"]),
                                ("destination", r["s_dest"] * 0.8, r["destination"])),
                               key=lambda x: (x[2] is not None and q.lower() in x[2].lower(), x[1]))[::2]
            hits.append(SearchHit(kind="vessel", id=r["mmsi"], label=r["name"] or str(r["mmsi"]),
                                  matched_field=field, matched_value=value or "", score=round(float(r["score"]), 3),
                                  last_seen=r["last_seen"], vessel_class=r["vessel_class"]))
        ports = await fetch_all(conn, "SELECT id, name FROM ports WHERE name ILIKE %s ORDER BY name LIMIT 5",
                                (f"%{q}%",))
        for p in ports:
            name = p["name"].lower()
            score = 1.0 if name == q.lower() else 0.9 if name.startswith(q.lower()) else 0.5
            hits.append(SearchHit(kind="port", id=p["id"], label=p["name"], matched_field="name",
                                  matched_value=p["name"], score=score))
        hits.sort(key=lambda h: h.score, reverse=True)  # stable: vessel order kept within equal scores
    return Envelope[list[SearchHit]](data=hits[:limit], meta=make_meta("mixed"))


@router.post("/anomalies/{anomaly_id}/status", response_model=Envelope[Anomaly],
             summary="Triage an anomaly (acknowledge / dismiss / confirm); recorded in the audit log")
async def set_anomaly_status(principal: Analyst, conn: Conn, anomaly_id: int, body: AnomalyStatusIn) -> Envelope[Anomaly]:
    row = await fetch_one(conn, """
        UPDATE anomalies SET status = %s, status_note = %s, status_by = %s, status_at = now()
        WHERE id = %s RETURNING id""", (body.status, body.note, principal.subject, anomaly_id))
    if not row:
        raise HTTPException(status_code=404, detail=f"anomaly {anomaly_id} not found")
    await conn.execute("INSERT INTO audit_log (actor, action, entity, entity_id, details) VALUES (%s, %s, %s, %s, %s)",
                       (principal.subject, "anomaly.status", "anomaly", str(anomaly_id),
                        json.dumps({"status": body.status, "note": body.note})))
    updated = await fetch_one(conn, ANOMALY_SELECT + " WHERE id = %s", (anomaly_id,))
    assert updated
    return Envelope[Anomaly](data=Anomaly(**updated), meta=make_meta("derived", method=updated["method"]))


@router.get("/analytics/baselines", response_model=Envelope[list[Baseline]], tags=["analytics"],
            summary="Per-class/area baselines with sample sizes (detectors refuse to flag below the minimum)")
async def baselines(_: Viewer, conn: Conn, metric: str | None = None,
                    vessel_class: Annotated[str | None, Query(alias="class")] = None) -> Envelope[list[Baseline]]:
    where, params = [], []
    if metric:
        where.append("metric = %s")
        params.append(metric)
    if vessel_class:
        where.append("vessel_class = %s")
        params.append(vessel_class)
    rows = await fetch_all(conn, "SELECT * FROM baselines" + (" WHERE " + " AND ".join(where) if where else "")
                           + " ORDER BY metric, vessel_class, area", params)
    out = []
    for r in rows:
        min_n, min_v = MIN_SAMPLE.get(r["metric"], (0, 0))
        out.append(Baseline(**r, usable=r["n"] >= min_n and r["vessels"] >= min_v, min_n=min_n, min_vessels=min_v))
    newest = max((r["computed_at"] for r in rows), default=None)
    return Envelope[list[Baseline]](data=out, meta=make_meta(
        "derived", newest, method="aquatrace.baselines.v1",
        notes=["Baselines below the minimum sample are stored for transparency but never used to flag."]))


@router.get("/analytics/status", response_model=Envelope[AnalyticsStatus], tags=["analytics"],
            summary="Analytics worker health, recent runs, findings created and suppressed (with reasons)")
async def analytics_status(_: Viewer, conn: Conn) -> Envelope[AnalyticsStatus]:
    runs = await fetch_all(conn, """
        SELECT DISTINCT ON (job) id, job, started_at, finished_at, vessels, created, suppressed, error
        FROM analytics_runs ORDER BY job, started_at DESC""")
    hour = await fetch_all(conn, "SELECT created, suppressed FROM analytics_runs WHERE started_at > now() - interval '1 hour'")
    created: dict[str, int] = {}
    suppressed: dict[str, int] = {}
    for r in hour:
        for k, v in r["created"].items():
            created[k] = created.get(k, 0) + v
        for k, v in r["suppressed"].items():
            suppressed[k] = suppressed.get(k, 0) + v
    open_rows = await fetch_all(conn, "SELECT type, count(*) AS n FROM anomalies WHERE status = 'open' GROUP BY type")
    latest = max((r["finished_at"] for r in runs if r["finished_at"]), default=None)
    if latest is None:
        status = "never_run"
    else:
        age = await fetch_one(conn, "SELECT now() - %s::timestamptz > interval '10 minutes' AS stale", (latest,))
        status = "stale" if age and age["stale"] else "ok"
    data = AnalyticsStatus.model_validate(dict(worker_status=status, last_runs=runs,
                           suppressed_last_hour=dict(sorted(suppressed.items(), key=lambda x: -x[1])),
                           created_last_hour=created,
                           open_anomalies_by_type={r["type"]: r["n"] for r in open_rows}))
    return Envelope[AnalyticsStatus](data=data, meta=make_meta("derived", latest))


# -- assets (public: loaded by <img> tags, which cannot send bearer tokens) ----------------------
_SAFE = re.compile(r"^[A-Za-z0-9_.-]{1,80}\.(jpg|jpeg|png|webp|svg)$")


def _serve(base: Path, name: str) -> FileResponse:
    if not _SAFE.match(name) or ".." in name:
        raise HTTPException(status_code=404, detail="not found")
    path = (base / name).resolve()
    if base.resolve() not in path.parents or not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


@assets.get("/silhouettes/{name}", summary="Type silhouette SVG (illustrative)", response_class=FileResponse)
async def silhouette(name: str) -> FileResponse:
    if name.removesuffix(".svg") not in SILHOUETTES:
        raise HTTPException(status_code=404, detail="unknown silhouette")
    return _serve(SILHOUETTE_DIR, name)


@assets.get("/photos/{name}", summary="Operator-supplied photo", response_class=FileResponse)
async def operator_photo(name: str) -> FileResponse:
    return _serve(Path(get_api_settings().photos_dir), name)


@assets.get("/photo-cache/{name}", summary="Cached provider thumbnail", response_class=FileResponse)
async def cached_photo(name: str) -> FileResponse:
    return _serve(Path(get_api_settings().photo_cache_dir), name)
