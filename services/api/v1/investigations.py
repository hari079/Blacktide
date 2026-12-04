"""``/api/v1/investigations``: grounded, independently validated investigation reports (Phase 8)."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from investigation.agents import run_answer, run_investigation
from investigation.pdf import render_pdf
from pydantic import BaseModel, Field, model_validator

from services.api.v1.auth import Analyst, Viewer
from services.api.v1.common import Envelope, make_meta
from services.api.v1.config import get_api_settings
from services.api.v1.db import fetch_all, fetch_one, get_conn, pool_connection
from services.api.v1.queries import DBConn

router = APIRouter(prefix="/api/v1/investigations", tags=["investigations"])
Conn = Annotated[DBConn, Depends(get_conn)]
_running: set[asyncio.Task[None]] = set()


class InvestigationIn(BaseModel):
    question: str | None = Field(default=None, max_length=1000,
                                 examples=["Did 235070805 show signs of spoofing or go dark?"])
    mmsi: list[int] | None = Field(default=None, max_length=5)
    window: Literal["6h", "24h", "7d"] = "24h"

    @model_validator(mode="after")
    def _target(self) -> InvestigationIn:
        if not self.question and not self.mmsi:
            raise ValueError("give a question, an mmsi list, or both")
        return self


class InvestigationOut(BaseModel):
    id: str
    status: Literal["running", "validated", "blocked", "failed", "unanswered"]
    created_by: str
    question: str | None
    mmsi: list[int] | None
    window: str
    created_at: str
    completed_at: str | None
    error: str | None
    origin: Literal["analyst", "trigger"] = Field(default="analyst", description="'trigger': started automatically "
                                                  "by a data agent's signed trigger")
    trigger_id: int | None = None
    report: dict[str, Any] | None = Field(description="Released only when every claim was verified, or (status unanswered) guidance on what can be asked")
    validation: dict[str, Any] | None
    trace: list[dict[str, Any]]


def _out(r: dict[str, Any]) -> InvestigationOut:
    validated = r["status"] == "validated"
    released = r["status"] in ("validated", "unanswered")  # an unanswered report holds guidance, no facts
    validation = r["validation"]
    if validation and not validated:
        validation = {k: validation[k] for k in ("status", "counts", "blocking", "method") if k in validation}
    return InvestigationOut(
        id=str(r["id"]), status=r["status"], created_by=r["created_by"], question=r["question"], mmsi=r["mmsi"],
        window=r["window_name"], created_at=r["created_at"].isoformat(),
        completed_at=r["completed_at"].isoformat() if r["completed_at"] else None, error=r["error"],
        origin=r.get("origin") or "analyst", trigger_id=r.get("trigger_id"),
        report=r["report"] if released else None, validation=validation, trace=r["trace"] or [])


async def _execute(inv_id: str, body: InvestigationIn) -> None:
    result = await run_investigation(get_api_settings().database_url, inv_id, body.question, body.mmsi, body.window)
    async with pool_connection() as conn:
        await conn.execute("""
            UPDATE investigations SET status = %s, report = %s, validation = %s, trace = %s, error = %s,
                   mmsi = COALESCE(%s, mmsi), completed_at = now() WHERE id = %s""",
            (result["status"], json.dumps(result.get("report"), default=str), json.dumps(result.get("validation"), default=str),
             json.dumps(result.get("trace", []), default=str), result.get("error"), result.get("mmsi"), inv_id))
        await conn.execute("INSERT INTO audit_log (actor, action, entity, entity_id, details) VALUES (%s, %s, %s, %s, %s)",
                           ("system", "investigation.completed", "investigation", inv_id,
                            json.dumps({"status": result["status"], "counts": (result.get("validation") or {}).get("counts")})))


@router.post("", response_model=Envelope[InvestigationOut], status_code=202,
             summary="Start an investigation (question and/or MMSIs); grounded claims, independently validated")
async def create(principal: Analyst, conn: Conn, body: InvestigationIn,
                 wait: Annotated[bool, Query(description="block until finished (<= 120 s)")] = False
                 ) -> Envelope[InvestigationOut]:
    inv_id = str(uuid.uuid4())
    await conn.execute("""INSERT INTO investigations (id, created_by, question, mmsi, window_name, status)
                          VALUES (%s, %s, %s, %s, %s, 'running')""",
                       (inv_id, principal.subject, body.question, body.mmsi, body.window))
    await conn.execute("INSERT INTO audit_log (actor, action, entity, entity_id, details) VALUES (%s, %s, %s, %s, %s)",
                       (principal.subject, "investigation.create", "investigation", inv_id,
                        json.dumps(body.model_dump())))
    task = asyncio.create_task(_execute(inv_id, body))
    _running.add(task)
    task.add_done_callback(_running.discard)
    if wait:
        try:
            await asyncio.wait_for(asyncio.shield(task), 120)
        except TimeoutError:
            pass
    row = await fetch_one(conn, "SELECT * FROM investigations WHERE id = %s", (inv_id,))
    assert row
    return Envelope[InvestigationOut](data=_out(row), meta=make_meta("derived", method="aquatrace.investigation.v1"))


class AIAnswer(BaseModel):
    status: Literal["grounded", "withheld", "unavailable"]
    text: str | None = Field(description="Direct answer with [Cn] citations; only when status is grounded")
    cited: list[str]
    reason: str
    model: str | None
    question: str | None
    ms: int | None = None
    attempts: list[dict[str, Any]] = []
    fallback: dict[str, Any] | None = Field(default=None, description="When the model's wording is not released: the "
                                            "verified template answer, {text, cited}")


@router.post("/{investigation_id}/answer", response_model=Envelope[AIAnswer],
             summary="Direct natural-language answer from a local LLM, written only from verified claims")
async def ai_answer(_: Viewer, conn: Conn, investigation_id: uuid.UUID,
                    refresh: Annotated[bool, Query(description="write a new answer even if one is stored")] = False
                    ) -> Envelope[AIAnswer]:
    row = await fetch_one(conn, "SELECT * FROM investigations WHERE id = %s", (str(investigation_id),))
    if not row:
        raise HTTPException(status_code=404, detail="investigation not found")
    if row["status"] != "validated" or not row["report"]:
        raise HTTPException(status_code=409, detail=f"only validated reports get an answer (status: {row['status']})")
    stored = row["report"].get("ai_answer")
    if stored and not refresh and stored.get("status") != "unavailable":
        return Envelope[AIAnswer](data=AIAnswer(**stored), meta=make_meta("derived", method="stored"))
    result = await run_answer(get_api_settings().database_url, str(investigation_id), row["question"], row["report"])
    result.pop("trace", None)
    data = AIAnswer(**{k: result.get(k) for k in AIAnswer.model_fields if k in result})
    await conn.execute("UPDATE investigations SET report = jsonb_set(report, '{ai_answer}', %s) WHERE id = %s",
                       (json.dumps(data.model_dump()), str(investigation_id)))
    return Envelope[AIAnswer](data=data, meta=make_meta("derived", method="answer agent (local LLM) + grounding check"))


@router.get("", response_model=Envelope[list[InvestigationOut]], summary="Recent investigations")
async def list_(_: Viewer, conn: Conn, limit: Annotated[int, Query(ge=1, le=100)] = 20,
                origin: Annotated[Literal["analyst", "trigger"] | None, Query(description="only this origin")] = None
                ) -> Envelope[list[InvestigationOut]]:
    rows = await fetch_all(conn, "SELECT * FROM investigations WHERE (%s::text IS NULL OR origin = %s) "
                                 "ORDER BY created_at DESC LIMIT %s", (origin, origin, limit))
    return Envelope[list[InvestigationOut]](data=[_out(r) for r in rows], meta=make_meta("derived"))


@router.get("/{investigation_id}", response_model=Envelope[InvestigationOut], summary="Investigation status / report")
async def get(_: Viewer, conn: Conn, investigation_id: uuid.UUID) -> Envelope[InvestigationOut]:
    row = await fetch_one(conn, "SELECT * FROM investigations WHERE id = %s", (str(investigation_id),))
    if not row:
        raise HTTPException(status_code=404, detail="investigation not found")
    notes = []
    if row["status"] == "blocked":
        notes.append("Report withheld: the validator found claims that do not match the database (see "
                     "validation.blocking).")
    return Envelope[InvestigationOut](data=_out(row), meta=make_meta("derived", notes=notes))


class MapTrack(BaseModel):
    coordinates: list[list[float]]
    times: list[str]
    sog: list[float | None]


class MapFix(BaseModel):
    lat: float
    lon: float
    t: str
    sog: float | None = None
    cog: float | None = None


class MapVessel(BaseModel):
    mmsi: int
    name: str | None = None
    role: Literal["subject", "partner", "nearby"]
    track: MapTrack | None = None
    last: MapFix | None = None
    events: list[int] = []


class MapEvent(BaseModel):
    id: int
    mmsi: int
    name: str | None = None
    type: str
    severity: str
    status: str
    t: str
    lat: float
    lon: float
    summary: str | None = None
    other_mmsi: int | None = None
    line: list[list[float]] | None = Field(None, description="[[lon, lat], [lon, lat]]: jump or closest-approach")
    claim: str | None = Field(None, description="the report claim that cites this finding")
    cpa_nm: float | None = None
    tcpa_min: float | None = None
    distance_nm: float | None = None
    implied_knots: float | None = None
    duration_min: float | None = None
    min_distance_nm: float | None = None
    center: list[float] | None = None


class MapNearby(BaseModel):
    lat: float
    lon: float
    radius_nm: float
    found: int
    mmsi: list[int]


class MapPort(BaseModel):
    name: str
    lat: float
    lon: float
    mmsi: int
    arrival: str
    departure: str | None = None
    dwell_minutes: float | None = None


class MapArea(BaseModel):
    id: str
    name: str
    boxes: list[list[list[float]]] = Field(description="[[lat_min, lon_min], [lat_max, lon_max]] per box")


class MapHighlight(BaseModel):
    mmsi: int
    name: str | None = None
    kind: Literal["speed", "risk"]
    label: str
    claim: str
    lat: float
    lon: float
    t: str
    cog: float | None = None


class InvestigationMap(BaseModel):
    mode: str
    window: dict[str, str]
    focus: list[str]
    vessels: list[MapVessel]
    events: list[MapEvent]
    nearby_checks: list[MapNearby]
    ports: list[MapPort]
    areas: list[MapArea]
    highlights: list[MapHighlight] = []


@router.get("/{investigation_id}/map", response_model=Envelope[InvestigationMap],
            summary="Where the evidence happened: tracks, findings, partners, port calls and the area searched")
async def investigation_map(_: Viewer, conn: Conn, investigation_id: uuid.UUID) -> Envelope[InvestigationMap]:
    from investigation.geo import investigation_map as build

    row = await fetch_one(conn, "SELECT * FROM investigations WHERE id = %s", (str(investigation_id),))
    if not row:
        raise HTTPException(status_code=404, detail="investigation not found")
    if not row["report"] or row["status"] != "validated":  # withheld reports stay withheld, maps included
        raise HTTPException(status_code=409, detail="only a validated report can be mapped")
    return Envelope[InvestigationMap](data=InvestigationMap.model_validate(await build(conn, row)),
                                      meta=make_meta("derived"))


@router.get("/{investigation_id}/export", summary="Export a validated report as JSON or PDF",
            responses={200: {"content": {"application/pdf": {}, "application/json": {}}},
                       409: {"description": "Not validated (running, blocked or failed)"}})
async def export(_: Viewer, conn: Conn, investigation_id: uuid.UUID,
                 format: Literal["json", "pdf"] = "json") -> Response:  # noqa: A002
    row = await fetch_one(conn, "SELECT * FROM investigations WHERE id = %s", (str(investigation_id),))
    if not row:
        raise HTTPException(status_code=404, detail="investigation not found")
    if row["status"] != "validated":
        raise HTTPException(status_code=409, detail=f"only validated reports can be exported (status: {row['status']})")
    inv = {"id": str(row["id"]), "report": row["report"], "validation": row["validation"]}
    if format == "pdf":
        return Response(render_pdf(inv), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="investigation-{row["id"]}.pdf"'})
    return Response(json.dumps(inv, default=str, indent=2), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="investigation-{row["id"]}.json"'})
