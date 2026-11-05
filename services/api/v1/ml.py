"""Phase 7 endpoints: similar behaviour, fused risk, model cards, learned lanes."""

from __future__ import annotations

import json
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from models import registry, serving
from services.api.v1.auth import Viewer
from services.api.v1.common import Envelope, make_meta
from services.api.v1.config import get_api_settings
from services.api.v1.db import fetch_all, fetch_one, get_conn
from services.api.v1.queries import DBConn

router = APIRouter(prefix="/api/v1", tags=["ml"])
Conn = Annotated[DBConn, Depends(get_conn)]
MMSI = Annotated[int, Path(ge=100_000_000, le=999_999_999)]


class Neighbour(BaseModel):
    mmsi: int
    source: str = Field(description="'dma:<day>' (reference corpus, Danish waters) or 'aisstream'")
    start: str
    end: str
    distance: float
    lat: float
    lon: float
    most_similar_features: list[dict[str, Any]]


class SimilarResult(BaseModel):
    mmsi: int
    available: bool
    reason: str | None = None
    model: str | None = None
    version: str | None = None
    cohort: str | None = None
    window_end: str | None = None
    neighbours: list[Neighbour] = []
    mean_distance: float | None = None
    rarity_percentile: float | None = None


class Contribution(BaseModel):
    signal: str
    available: bool
    weight: float
    contribution: float
    value: float | None = None
    reason: str | None = None
    evidence: dict[str, Any] | None = None


class RiskPoint(BaseModel):
    computed_at: str
    risk_score: float
    level: str


class RiskResult(BaseModel):
    mmsi: int
    available: bool
    risk_score: float | None = None
    level: Literal["NOMINAL", "WARNING", "CRITICAL"] | None = None
    computed_at: str | None = None
    window_end: str | None = None
    thresholds: dict[str, float] | None = None
    contributions: list[Contribution] = []
    model_versions: dict[str, str] = {}
    method: str | None = None
    history_24h: list[RiskPoint] = []
    reason: str | None = None


class ModelCardOut(BaseModel):
    name: str
    version: str
    task: str
    algorithm: str
    created_at: str
    is_promoted: bool
    gate: dict[str, Any]
    metrics: dict[str, Any]
    baseline: dict[str, Any]
    thresholds: dict[str, Any]
    data: dict[str, Any]
    features: list[str]
    intended_use: str
    limitations: list[str]


@router.get("/vessels/{mmsi}/similar", response_model=Envelope[SimilarResult], tags=["vessels"],
            summary="Behavioural neighbours of the vessel's last 30 minutes (same class cohort)")
async def similar(_: Viewer, conn: Conn, mmsi: MMSI, k: Annotated[int, Query(ge=1, le=50)] = 10
                  ) -> Envelope[SimilarResult]:
    if not await fetch_one(conn, "SELECT 1 FROM vessels WHERE mmsi = %s", (mmsi,)):
        raise HTTPException(status_code=404, detail=f"vessel {mmsi} not found")
    win, reason = await serving.live_window(conn, get_api_settings().database_url, mmsi)
    if win is None:
        return Envelope[SimilarResult](data=SimilarResult(mmsi=mmsi, available=False, reason=reason),
                                       meta=make_meta("derived"))
    res = serving.similar(win, mmsi, k=k)
    if res is None:
        return Envelope[SimilarResult](data=SimilarResult(mmsi=mmsi, available=False,
                                                          reason="no promoted similarity model"),
                                       meta=make_meta("derived"))
    data = SimilarResult(mmsi=mmsi, available=bool(res["neighbours"]), reason=res.get("reason"),
                         window_end=win.last["t"], **{k_: v for k_, v in res.items() if k_ != "reason"})
    return Envelope[SimilarResult](data=data, meta=make_meta(
        "derived", method=f"{res['model']}@{res['version']}", window="last 30 min",
        notes=["Similarity is behavioural (speed/turn/shape), not identity.",
               "Reference windows from 'dma:*' are historical traffic in Danish waters."]))


@router.get("/vessels/{mmsi}/risk", response_model=Envelope[RiskResult], tags=["vessels"],
            summary="Fused 0-1 risk score with level and itemised contributions (rules + models)")
async def vessel_risk(_: Viewer, conn: Conn, mmsi: MMSI) -> Envelope[RiskResult]:
    row = await fetch_one(conn, "SELECT * FROM risk_scores WHERE mmsi = %s", (mmsi,))
    if not row:
        if not await fetch_one(conn, "SELECT 1 FROM vessels WHERE mmsi = %s", (mmsi,)):
            raise HTTPException(status_code=404, detail=f"vessel {mmsi} not found")
        return Envelope[RiskResult](data=RiskResult(mmsi=mmsi, available=False, reason=(
            "not scored yet: the analytics worker scores vessels seen in the last 15 minutes every 5 minutes")),
            meta=make_meta("derived"))
    hist = await fetch_all(conn, """SELECT computed_at, risk_score, level FROM risk_history
                                    WHERE mmsi = %s AND computed_at > now() - interval '24 hours'
                                    ORDER BY computed_at""", (mmsi,))
    data = RiskResult(
        mmsi=mmsi, available=True, risk_score=round(float(row["risk_score"]), 4), level=row["level"],
        computed_at=row["computed_at"].isoformat(),
        window_end=row["window_end"].isoformat() if row["window_end"] else None, thresholds=row["thresholds"],
        contributions=row["contributions"], model_versions=row["model_versions"], method=row["method"],
        history_24h=[RiskPoint(computed_at=h["computed_at"].isoformat(), risk_score=round(float(h["risk_score"]), 4),
                               level=h["level"]) for h in hist])
    return Envelope[RiskResult](data=data, meta=make_meta("derived", row["computed_at"], method=row["method"]))


def _card_out(c: dict[str, Any]) -> ModelCardOut:
    return ModelCardOut.model_validate({**c, "thresholds": c.get("thresholds") or {}})


@router.get("/models", response_model=Envelope[list[ModelCardOut]], summary="Model cards (all versions)")
async def models(_: Viewer, promoted_only: bool = False) -> Envelope[list[ModelCardOut]]:
    cards = [c for c in registry.list_models() if c["is_promoted"] or not promoted_only]
    return Envelope[list[ModelCardOut]](data=[_card_out(c) for c in cards], meta=make_meta(
        "derived", notes=["Only promoted versions are served; promotion requires beating the baseline on the "
                          "held-out test split (see gate)."]))


@router.get("/models/{name}", response_model=Envelope[ModelCardOut], summary="Card of the promoted (or latest) version")
async def model(_: Viewer, name: str) -> Envelope[ModelCardOut]:
    cards = [c for c in registry.list_models() if c["name"] == name]
    if not cards:
        raise HTTPException(status_code=404, detail=f"model {name} not found")
    card = next((c for c in cards if c["is_promoted"]), cards[0])
    return Envelope[ModelCardOut](data=_card_out(card), meta=make_meta("derived"))


@router.get("/fleet/lanes", tags=["fleet"], summary="Learned traffic lanes (GeoJSON) from a promoted lane model")
async def lanes(_: Viewer, model_name: Annotated[Literal["lanes_dma", "lanes_live"], Query(alias="model")] = "lanes_live"
                ) -> dict[str, Any]:
    version = registry.promoted_version(model_name)
    if version is None:
        raise HTTPException(status_code=404, detail=f"{model_name} has no promoted version")
    geo = json.loads((registry.model_dir(model_name, version) / "lanes.geojson").read_text(encoding="utf-8"))
    return {"data": geo, "meta": make_meta("derived", method=f"{model_name}@{version}").model_dump(mode="json")}
