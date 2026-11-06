"""Wire protocol for ``WS /ws/v1/stream`` (``aquatrace.stream.v1``).

Client -> server: ``auth``, ``subscribe``, ``unsubscribe``, ``resync``, ``ping``, ``pong``.
Server -> client: ``hello``, ``snapshot``, ``delta``, ``anomaly_created``, ``zone_event``,
``ingestion_status``, ``ping``, ``pong``, ``error``.

Every state-carrying server message has ``seq`` (+1 per message, starting at 1 for the
first snapshot). On a gap, or after reconnecting, send ``{"type": "resync"}``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, field_validator

PROTOCOL = "aquatrace.stream.v1"
LatLon = Annotated[list[float], Field(min_length=2, max_length=2, description="[lat, lon]")]


# -- client -> server --------------------------------------------------------------
class Filters(BaseModel):
    class_: list[str] | None = Field(default=None, alias="class", description="vessel classes")
    mmsi: list[int] | None = Field(default=None, max_length=500)
    seen_within_minutes: int = Field(default=30, ge=1, le=1440)

    model_config = {"populate_by_name": True}


class SubscribeMsg(BaseModel):
    type: Literal["subscribe"]
    bbox: list[LatLon] | None = Field(
        default=None, min_length=2, max_length=2,
        description="[[lat_sw, lon_sw], [lat_ne, lon_ne]]; lon_sw > lon_ne crosses the antimeridian")
    filters: Filters = Field(default_factory=Filters)
    zoom: float | None = Field(default=None, ge=0, le=22, description="map zoom; low zoom -> clusters")

    @field_validator("bbox")
    @classmethod
    def _bbox(cls, v: list[list[float]] | None) -> list[list[float]] | None:
        if v is None:
            return v
        (lat1, lon1), (lat2, lon2) = v
        if not (-90 <= lat1 < lat2 <= 90 and -180 <= lon1 <= 180 and -180 <= lon2 <= 180):
            raise ValueError("bbox must be [[lat_sw, lon_sw], [lat_ne, lon_ne]] with lat_sw < lat_ne")
        return v


class AuthMsg(BaseModel):
    type: Literal["auth"]
    token: str = Field(min_length=1, max_length=4096)


class SimpleClientMsg(BaseModel):
    type: Literal["unsubscribe", "resync", "ping", "pong"]


ClientMessage = Annotated[SubscribeMsg | AuthMsg | SimpleClientMsg, Field(discriminator="type")]
client_message_adapter: TypeAdapter[Any] = TypeAdapter(ClientMessage)  # type: ignore[arg-type]  # mypy cannot type Annotated unions


# -- server -> client --------------------------------------------------------------
class VesselUpdate(BaseModel):
    mmsi: int
    lat: float
    lon: float
    sog: float | None
    cog: float | None
    heading: int | None
    nav_status: int | None
    event_time: str
    received_at: str | None = Field(default=None, description="arrival at AquaTrace; use it to measure latency")
    vessel_class: str | None
    name: str | None
    suspect_jump: bool


class Cluster(BaseModel):
    cell: str
    lat: float = Field(description="mean latitude of members")
    lon: float
    count: int
    classes: dict[str, int]


class AnomalyRef(BaseModel):
    id: int
    mmsi: int
    type: str
    severity: str


class Limits(BaseModel):
    min_update_interval_s: float
    batch_interval_s: float
    max_updates_per_delta: int
    max_vessels_before_clustering: int
    cluster_below_zoom: float
    heartbeat_s: float
    idle_timeout_s: float


class HelloMsg(BaseModel):
    type: Literal["hello"] = "hello"
    protocol: Literal["aquatrace.stream.v1"] = "aquatrace.stream.v1"
    server_time: str
    subject: str
    limits: Limits


class SnapshotMsg(BaseModel):
    type: Literal["snapshot"] = "snapshot"
    seq: int
    ts: str
    reason: Literal["subscribe", "resync", "overflow"]
    mode: Literal["vessels", "clusters"]
    vessels: list[VesselUpdate]
    clusters: list[Cluster]
    total: int = Field(description="vessels matching the subscription")
    source: Literal["aisstream", "simulated"] = "aisstream"


class DeltaMsg(BaseModel):
    type: Literal["delta"] = "delta"
    seq: int
    ts: str
    updates: list[VesselUpdate]
    removed: list[int] = Field(description="MMSIs that left the bbox, stopped matching, or went stale")
    anomalies: list[AnomalyRef]
    clusters: list[Cluster] | None = Field(default=None, description="full replacement, cluster mode only")
    pending: int = Field(description="updates held back by throttling/payload cap, sent next")


class AnomalyCreatedMsg(BaseModel):
    type: Literal["anomaly_created"] = "anomaly_created"
    seq: int
    ts: str
    anomaly: dict[str, Any]


class ZoneEventMsg(BaseModel):
    type: Literal["zone_event"] = "zone_event"
    seq: int
    ts: str
    event: dict[str, Any]


class IngestionStatusMsg(BaseModel):
    type: Literal["ingestion_status"] = "ingestion_status"
    seq: int
    ts: str
    status: Literal["ok", "degraded", "down"]
    instances: list[dict[str, Any]]


class PingMsg(BaseModel):
    type: Literal["ping", "pong"]
    ts: str


class ErrorMsg(BaseModel):
    type: Literal["error"] = "error"
    code: str
    detail: str


ServerMessage = Annotated[
    HelloMsg | SnapshotMsg | DeltaMsg | AnomalyCreatedMsg | ZoneEventMsg | IngestionStatusMsg | PingMsg | ErrorMsg,
    Field(discriminator="type"),
]

# Close codes
CLOSE_UNAUTHORIZED = 4401
CLOSE_AUTH_TIMEOUT = 4408
CLOSE_IDLE = 4000
CLOSE_TOO_MANY = 4429
CLOSE_TRY_LATER = 1013
