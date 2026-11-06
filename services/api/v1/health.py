"""``/api/v1/health`` and ``/api/v1/health/ingestion``.

The ingestion process writes a metrics snapshot to ``ingestion_status`` every
few seconds; this endpoint combines it with live counts from the database.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast

import psycopg
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from services.api.v1.db import get_conn
from services.api.v1.queries import DBConn

router = APIRouter(prefix="/api/v1/health", tags=["health"])

STATUS_STALE_S = 30.0
MESSAGE_STALE_S = 120.0


class Meta(BaseModel):
    source: str = Field(description="aisstream | simulated | derived")
    generated_at: datetime
    data_age_seconds: float | None = Field(description="Age of the newest underlying data")


class ActiveVessels(BaseModel):
    last_5_min: int
    last_15_min: int
    last_60_min: int


class IngestionInstance(BaseModel):
    instance: str
    status: Literal["ok", "degraded", "down"]
    status_reason: str | None
    source: str
    regions: list[str]
    updated_at: datetime
    snapshot_age_s: float
    connected: bool
    reconnect_count: int
    last_error: str | None
    last_message_age_s: float | None
    messages_total: dict[str, int]
    messages_per_sec_60s: dict[str, float]
    messages_by_region: dict[str, int]
    rejects_total: dict[str, int]
    reject_rate: float
    flags_total: dict[str, int]
    queue_depth: int
    queue_max: int
    dropped_queue_full: int
    writer_buffer: int
    rows_written: dict[str, int]
    write_failures: int
    last_flush_ms: float | None


class IngestionHealth(BaseModel):
    status: Literal["ok", "degraded", "down"]
    instances: list[IngestionInstance]
    active_vessels: ActiveVessels
    positions_last_5_min: int
    rejects_last_hour: dict[str, int] = Field(description="Persisted rejects by reason, last 60 min")
    meta: Meta

    model_config = {
        "json_schema_extra": {
            "example": {
                "status": "ok",
                "instances": [{
                    "instance": "aisstream-1", "status": "ok", "status_reason": None,
                    "source": "aisstream", "regions": ["english_channel", "singapore_malacca"],
                    "updated_at": "2026-11-04T18:30:00Z", "snapshot_age_s": 2.1,
                    "connected": True, "reconnect_count": 0, "last_error": None,
                    "last_message_age_s": 0.3,
                    "messages_total": {"PositionReport": 812, "ShipStaticData": 301},
                    "messages_per_sec_60s": {"PositionReport": 2.7, "ShipStaticData": 1.0},
                    "messages_by_region": {"english_channel": 760},
                    "rejects_total": {"duplicate": 3}, "reject_rate": 0.0027,
                    "flags_total": {"heading_not_available": 120},
                    "queue_depth": 0, "queue_max": 20000, "dropped_queue_full": 0,
                    "writer_buffer": 4, "rows_written": {"vessel_positions": 809},
                    "write_failures": 0, "last_flush_ms": 6.2,
                }],
                "active_vessels": {"last_5_min": 410, "last_15_min": 655, "last_60_min": 902},
                "positions_last_5_min": 840,
                "rejects_last_hour": {"duplicate": 3},
                "meta": {"source": "aisstream", "generated_at": "2026-11-04T18:30:02Z",
                         "data_age_seconds": 0.8},
            }
        }
    }


Status = Literal["ok", "degraded", "down"]


def _instance_status(snap: dict[str, Any], age_s: float) -> tuple[Status, str | None]:
    if age_s > STATUS_STALE_S:
        return "down", f"no status update for {age_s:.0f}s (ingestion process not running?)"
    if not snap.get("connected"):
        return "degraded", f"disconnected: {snap.get('last_error') or 'reconnecting'}"
    msg_age = snap.get("last_message_age_s")
    if msg_age is None or msg_age > MESSAGE_STALE_S:
        return "degraded", "connected but no recent messages"
    if snap.get("dropped_queue_full"):
        return "degraded", "queue overflow dropped messages"
    return "ok", None


class PositionLatency(BaseModel):
    samples: int
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    max_ms: float | None


@router.get("/latency", response_model=PositionLatency,
            summary="Recent position latency, from the AISStream socket to the API event bus")
async def position_latency() -> PositionLatency:
    from services.realtime.kafka_feed import latency

    return PositionLatency(**latency.summary())


@router.get("", summary="API and database liveness")
async def health_v1(conn: Annotated[DBConn, Depends(get_conn)]) -> dict[str, str]:
    try:
        await conn.execute("SELECT 1")
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc
    return {"status": "ok"}


@router.get("/ingestion", response_model=IngestionHealth, summary="Live AIS ingestion health")
async def ingestion_health(conn: Annotated[DBConn, Depends(get_conn)]) -> IngestionHealth:
    now = datetime.now(UTC)
    try:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT instance, source, regions, snapshot, updated_at FROM ingestion_status"
            )
            rows = await cur.fetchall()
            await cur.execute(
                """
                SELECT count(*) FILTER (WHERE event_time > now() - interval '5 minutes')  AS m5,
                       count(*) FILTER (WHERE event_time > now() - interval '15 minutes') AS m15,
                       count(*) FILTER (WHERE event_time > now() - interval '60 minutes') AS m60,
                       max(received_at) AS newest
                FROM vessel_latest WHERE source = 'aisstream'
                """
            )
            active = cast(dict[str, Any], await cur.fetchone())
            await cur.execute(
                "SELECT count(*) AS n FROM vessel_positions "
                "WHERE event_time > now() - interval '5 minutes' AND source = 'aisstream'"
            )
            recent = await cur.fetchone()
            await cur.execute(
                "SELECT reason, count(*) AS n FROM ais_rejects "
                "WHERE received_at > now() - interval '1 hour' GROUP BY reason"
            )
            rejects = await cur.fetchall()
    except psycopg.Error as exc:
        raise HTTPException(status_code=503, detail="database unavailable") from exc

    instances: list[IngestionInstance] = []
    for row in rows:
        snap: dict[str, Any] = row["snapshot"]
        age = (now - row["updated_at"]).total_seconds()
        status, reason = _instance_status(snap, age)
        instances.append(IngestionInstance(
            instance=row["instance"], status=status, status_reason=reason, source=row["source"],
            regions=row["regions"], updated_at=row["updated_at"], snapshot_age_s=round(age, 1),
            connected=bool(snap.get("connected")) and status != "down",
            reconnect_count=snap.get("reconnect_count", 0), last_error=snap.get("last_error"),
            last_message_age_s=snap.get("last_message_age_s"),
            messages_total=snap.get("messages_total", {}),
            messages_per_sec_60s=snap.get("messages_per_sec_60s", {}),
            messages_by_region=snap.get("messages_by_region", {}),
            rejects_total=snap.get("rejects_total", {}), reject_rate=snap.get("reject_rate", 0.0),
            flags_total=snap.get("flags_total", {}), queue_depth=snap.get("queue_depth", 0),
            queue_max=snap.get("queue_max", 0), dropped_queue_full=snap.get("dropped_queue_full", 0),
            writer_buffer=snap.get("writer_buffer", 0), rows_written=snap.get("rows_written", {}),
            write_failures=snap.get("write_failures", 0), last_flush_ms=snap.get("last_flush_ms"),
        ))

    order = {"ok": 0, "degraded": 1, "down": 2}
    # Best instance wins: one healthy ingester means data is flowing.
    overall: Status = min((i.status for i in instances), key=order.__getitem__, default="down")
    newest: datetime | None = active["newest"]
    return IngestionHealth(
        status=overall,
        instances=instances,
        active_vessels=ActiveVessels(
            last_5_min=active["m5"], last_15_min=active["m15"], last_60_min=active["m60"]
        ),
        positions_last_5_min=recent["n"] if recent else 0,
        rejects_last_hour={r["reason"]: r["n"] for r in rejects},
        meta=Meta(
            source="aisstream",
            generated_at=now,
            data_age_seconds=round((now - newest).total_seconds(), 1) if newest else None,
        ),
    )
