"""Pydantic response/request models for ``/api/v1`` (source of the OpenAPI + TS contract)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from enrich.photos import Photo

VesselClass = Literal["cargo", "tanker", "passenger", "fishing", "tug", "military", "pleasure", "sar", "other"]
Severity = Literal["info", "low", "medium", "high", "critical"]


# -- vessels -------------------------------------------------------------------
class VesselSummary(BaseModel):
    """Lightweight record for maps and tables."""

    mmsi: int
    name: str | None
    imo: int | None
    call_sign: str | None
    vessel_class: VesselClass | None
    ship_type_code: int | None
    flag_iso2: str | None
    lat: float
    lon: float
    sog_knots: float | None
    cog_degrees: float | None
    heading_degrees: int | None
    nav_status: int | None
    nav_status_label: str | None
    event_time: datetime
    received_at: datetime | None
    region: str | None
    suspect_jump: bool
    has_open_anomaly: bool
    source: str

    model_config = {"json_schema_extra": {"example": {
        "mmsi": 563296500, "name": "ONE FOREVER", "imo": 9806079, "call_sign": "9V5591",
        "vessel_class": "cargo", "ship_type_code": 71, "flag_iso2": "SG", "lat": 50.12, "lon": -1.02,
        "sog_knots": 17.2, "cog_degrees": 245.0, "heading_degrees": 246, "nav_status": 0,
        "nav_status_label": "Under way using engine", "event_time": "2026-11-04T18:28:20Z",
        "received_at": "2026-11-04T18:28:21Z", "region": "english_channel", "suspect_jump": False,
        "has_open_anomaly": False, "source": "aisstream"}}}


class Flag(BaseModel):
    iso2: str | None
    country: str | None
    mid: int | None


class Identity(BaseModel):
    mmsi: int
    imo: int | None
    name: str | None
    call_sign: str | None
    flag: Flag
    ship_type_code: int | None
    ship_type_label: str | None
    vessel_class: VesselClass | None
    station_kind: str | None


class Dimensions(BaseModel):
    length_m: int | None
    beam_m: int | None
    draught_m: float | None
    to_bow_m: int | None = Field(description="AIS dimension A (antenna to bow)")
    to_stern_m: int | None = Field(description="AIS dimension B")
    to_port_m: int | None = Field(description="AIS dimension C")
    to_starboard_m: int | None = Field(description="AIS dimension D")


class Position(BaseModel):
    lat: float
    lon: float
    event_time: datetime
    received_at: datetime | None
    region: str | None
    suspect_jump: bool
    msg_type: str | None


class Kinematics(BaseModel):
    sog_knots: float | None
    cog_degrees: float | None
    heading_degrees: int | None
    rot_deg_min: float | None
    nav_status: int | None
    nav_status_label: str | None


class Voyage(BaseModel):
    destination: str | None
    eta: datetime | None


class AnomalyBrief(BaseModel):
    id: int
    type: str
    severity: Severity
    detected_at: datetime


class RiskSummary(BaseModel):
    status: Literal["not_computed", "computed"]
    risk_score: float | None = Field(description="0-1; null until Phase 7 risk fusion exists")
    level: Literal["NOMINAL", "WARNING", "CRITICAL"] | None
    open_anomalies: int
    max_open_severity: Severity | None
    recent_anomalies: list[AnomalyBrief]
    note: str | None


class DataQuality(BaseModel):
    score: float = Field(ge=0, le=1)
    method: str
    missing_static_fields: list[str]
    fixes_last_24h: int
    median_interval_s: float | None
    suspect_jumps_last_24h: int


class PublicInfo(BaseModel):
    source: str
    license: str | None = None
    wikidata_id: str | None = None
    wikidata_label: str | None = None
    vessel_class_name: str | None = None
    pennant_number: str | None = None


class VesselProfile(BaseModel):
    identity: Identity
    dimensions: Dimensions
    position: Position | None
    kinematics: Kinematics | None
    voyage: Voyage
    first_seen: datetime
    last_seen: datetime
    static_updated_at: datetime | None
    photo: Photo
    information_level: Literal["standard", "limited"] = Field(
        description="limited: only what the vessel broadcasts plus public sources (e.g. naval vessels)")
    public_info: PublicInfo | None
    risk: RiskSummary
    data_quality: DataQuality


# -- track / history ---------------------------------------------------------------
class TrackPoint(BaseModel):
    t: datetime
    sog: float | None
    cog: float | None
    suspect_jump: bool
    gap_before_s: float | None = Field(None, description="longest silence between the real fixes on the segment "
                                       "that ends at this point (simplification may hide fixes); null for the first")


class LineString(BaseModel):
    type: Literal["LineString"] = "LineString"
    coordinates: list[list[float]] = Field(description="[lon, lat] pairs, aligned with properties.points")


class TrackProperties(BaseModel):
    mmsi: int
    start: datetime
    end: datetime
    original_points: int
    returned_points: int
    simplified: bool
    tolerance_m: float | None
    points: list[TrackPoint]


class TrackFeature(BaseModel):
    type: Literal["Feature"] = "Feature"
    geometry: LineString | None = Field(description="null when fewer than 2 points")
    properties: TrackProperties


class PositionRow(BaseModel):
    event_time: datetime
    received_at: datetime
    lat: float
    lon: float
    sog_knots: float | None
    cog_degrees: float | None
    heading_degrees: int | None
    rot_deg_min: float | None
    nav_status: int | None
    msg_type: str
    suspect_jump: bool
    implied_speed_knots: float | None
    is_late: bool
    region: str | None
    source: str


class StaticHistoryRow(BaseModel):
    observed_at: datetime
    received_at: datetime
    msg_type: str
    name: str | None
    call_sign: str | None
    imo: int | None
    ship_type_code: int | None
    length_m: int | None
    beam_m: int | None
    draught_m: float | None
    destination: str | None
    eta: datetime | None
    source: str
    changed_fields: list[str] = Field(description="Fields that differ from the previous report of this type")


# -- analytics ---------------------------------------------------------------------
class Evidence(BaseModel):
    t: datetime
    lat: float
    lon: float
    sog: float | None = None
    cog: float | None = None
    nav_status: int | None = None


class SpeedBin(BaseModel):
    min_knots: float
    max_knots: float | None
    count: int


class StopEvent(BaseModel):
    start: datetime
    end: datetime
    duration_min: float
    lat: float
    lon: float
    kind: str
    nav_status: int | None
    fixes: int
    evidence: list[Evidence]
    port: PortRef | None = None
    basis: str | None = Field(default=None, description="why this stop kind (nav status / zone / port area)")


class GapEvent(BaseModel):
    start: datetime
    end: datetime
    duration_min: float
    last_known: Evidence
    resumed: Evidence
    distance_nm: float
    implied_speed_knots: float


class LoiterEvent(BaseModel):
    start: datetime
    end: datetime
    duration_min: float
    center: dict[str, float]
    max_radius_nm: float
    mean_sog_knots: float
    evidence: list[Evidence]


class CourseChange(BaseModel):
    from_: Evidence = Field(alias="from")
    to: Evidence
    change_deg: float

    model_config = {"populate_by_name": True}


class CourseChangeStats(BaseModel):
    samples: int
    mean_turn_rate_deg_min: float | None
    sharp_changes: int
    reversals: int
    examples: list[CourseChange]


class Completeness(BaseModel):
    fixes: int
    median_interval_s: float | None
    p90_interval_s: float | None
    observed_fraction: float
    sog_present: float
    cog_present: float
    heading_present: float
    suspect_jumps: int
    score: float
    score_method: str


class PortRef(BaseModel):
    id: int
    name: str
    country: str | None


class PortCall(BaseModel):
    port: PortRef
    arrival: datetime
    departure: datetime
    dwell_min: float
    method: str


class DestinationChange(BaseModel):
    observed_at: datetime
    from_destination: str | None
    to_destination: str | None


class VesselAnalytics(BaseModel):
    mmsi: int
    window: str
    window_start: datetime
    window_end: datetime
    computed_at: datetime
    resampled: str | None = Field(description="e.g. '1 fix per minute' for long windows")
    method: str
    params: dict[str, float | int]
    first_fix: Evidence | None
    last_fix: Evidence | None
    distance_nm: float
    distance_method: str
    avg_speed_knots: float | None
    avg_speed_over_ground_track_knots: float | None
    max_speed_knots: float | None
    max_speed_evidence: Evidence | None
    speed_histogram: list[SpeedBin]
    time_by_state_min: dict[str, float]
    stops: list[StopEvent]
    port_calls: list[PortCall]
    anchorage_dwell: list[StopEvent]
    ais_gaps: list[GapEvent]
    course_changes: CourseChangeStats
    straightness_index: float | None
    net_displacement_nm: float
    loitering: list[LoiterEvent]
    destination_changes: list[DestinationChange]
    data_completeness: Completeness
    cleaning: CleaningReport | None = None
    voyages: list[VoyageSegment] = []


class CleaningReport(BaseModel):
    input: int
    duplicates_removed: int
    spikes_removed: int
    spike_examples: list[dict[str, Any]]
    stationary_fixes_smoothed: int
    method: str


class VoyageSegment(BaseModel):
    start_time: datetime
    end_time: datetime
    origin_port: PortRef | None
    destination_port: PortRef | None
    distance_nm: float
    duration_min: float
    avg_sog_knots: float | None
    max_sog_knots: float | None
    fixes: int
    started_by: str
    ended_by: str
    complete: bool
    method: str


class VoyageRow(VoyageSegment):
    id: int
    computed_at: datetime


class PortCallRow(BaseModel):
    id: int
    port: PortRef
    arrival: datetime
    departure: datetime | None
    dwell_min: float | None
    kind: str | None
    method: str


class Baseline(BaseModel):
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
    mean: float | None
    window_days: float
    computed_at: datetime
    method: str
    usable: bool = Field(description="sample size meets the minimum for flagging")
    min_n: int
    min_vessels: int


class AnalyticsRun(BaseModel):
    id: int
    job: str
    started_at: datetime
    finished_at: datetime | None
    vessels: int | None
    created: dict[str, int]
    suppressed: dict[str, int]
    error: str | None


class AnalyticsStatus(BaseModel):
    worker_status: Literal["ok", "stale", "never_run"]
    last_runs: list[AnalyticsRun]
    suppressed_last_hour: dict[str, int]
    created_last_hour: dict[str, int]
    open_anomalies_by_type: dict[str, int]


class AnomalyStatusIn(BaseModel):
    status: Literal["open", "acknowledged", "dismissed", "confirmed"]
    note: str | None = Field(default=None, max_length=2000)


# -- prediction --------------------------------------------------------------------
class PredictedPoint(BaseModel):
    t: datetime
    minutes_ahead: float
    lat: float
    lon: float
    radius_nm: float


class Polygon(BaseModel):
    type: Literal["Polygon"] = "Polygon"
    coordinates: list[list[list[float]]]


class Prediction(BaseModel):
    mmsi: int
    available: bool
    reason: str | None = None
    method: str | None = None
    uncertainty_model: str | None = None
    from_fix: Evidence | None = None
    fix_age_min: float | None = None
    assumptions: dict[str, float | None] | None = None
    points: list[PredictedPoint] = []
    cone: Polygon | None = None


# -- compare -----------------------------------------------------------------------
class CompareVessel(BaseModel):
    mmsi: int
    name: str | None
    vessel_class: VesselClass | None
    flag_iso2: str | None
    distance_nm: float | None
    avg_speed_knots: float | None
    max_speed_knots: float | None
    completeness_score: float | None
    fixes: int
    track: TrackFeature


class SpeedSeries(BaseModel):
    start: datetime
    step_s: int
    times: list[datetime]
    series: dict[str, list[float | None]] = Field(description="mmsi -> SOG per time step (null = not observed)")


class CPA(BaseModel):
    reference_time: datetime
    current_distance_nm: float
    cpa_nm: float
    tcpa_min: float
    diverging: bool
    method: str


class Encounter(BaseModel):
    start: datetime
    end: datetime
    duration_min: float
    min_distance_nm: float
    evidence: dict[str, Any]
    in_port: PortRef | None = None


class PairResult(BaseModel):
    a: int
    b: int
    method: str
    params: dict[str, float]
    overlap_samples: int
    closest_approach: dict[str, Any] | None
    encounters: list[Encounter]
    rendezvous: list[Encounter]
    cpa_now: CPA | None


class Comparison(BaseModel):
    window: str
    window_start: datetime
    window_end: datetime
    vessels: list[CompareVessel]
    speed: SpeedSeries
    pairs: list[PairResult]


# -- fleet -------------------------------------------------------------------------
class RegionCoverage(BaseModel):
    region: str
    positions: int
    vessels: int


class WindowMetric(BaseModel):
    window_start: datetime
    window_end: datetime
    region: str
    active_vessels: int | None
    positions: int | None
    mean_sog_knots: float | None


class FleetSummary(BaseModel):
    window: str
    bbox: list[float] | None
    active_vessels: int
    positions: int
    messages_per_min: float
    mean_sog_knots: float | None
    class_breakdown: dict[str, int]
    anomaly_counts: dict[str, int]
    top_destinations: list[dict[str, Any]]
    coverage: list[RegionCoverage]
    ingestion_status: str


class DensityCellProps(BaseModel):
    positions: int
    mean_sog_knots: float | None


class DensityFeature(BaseModel):
    type: Literal["Feature"] = "Feature"
    geometry: Polygon
    properties: DensityCellProps


class DensityCollection(BaseModel):
    type: Literal["FeatureCollection"] = "FeatureCollection"
    resolution_deg: float
    features: list[DensityFeature]


# -- ports / zones -----------------------------------------------------------------
class Port(BaseModel):
    id: int
    name: str
    country: str | None
    unlocode: str | None
    lat: float
    lon: float
    source: str
    source_ref: str | None
    license: str | None


class PortVisit(BaseModel):
    mmsi: int
    name: str | None
    vessel_class: VesselClass | None
    first_inside: datetime
    last_inside: datetime
    dwell_min: float
    arrival_observed: bool
    departure_observed: bool


class PortActivity(BaseModel):
    port: Port
    window: str
    vessels_inside_now: list[VesselSummary]
    congestion: int = Field(description="Vessels inside now with SOG < 0.5 kn")
    arrivals: int
    departures: int
    visits: list[PortVisit]
    avg_dwell_min_completed: float | None
    method: str


class ZoneIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    kind: Literal["port", "anchorage", "chokepoint", "eez", "user"] = "user"
    geometry: dict[str, Any] = Field(description="GeoJSON Polygon or MultiPolygon (lon, lat)")
    alert_rules: dict[str, Any] = Field(default_factory=dict,
                                        description="e.g. {\"on\": [\"entry\"], \"classes\": [\"tanker\"]}")


class Zone(BaseModel):
    id: int
    name: str
    kind: str
    geometry: dict[str, Any]
    alert_rules: dict[str, Any]
    source: str
    created_by: str | None
    created_at: datetime


class ZoneEvent(BaseModel):
    mmsi: int
    type: Literal["entry", "exit"]
    t: datetime
    before: Evidence
    after: Evidence


# -- anomalies / search ------------------------------------------------------------
class Anomaly(BaseModel):
    id: int
    mmsi: int
    type: str
    severity: Severity
    score: float | None
    detected_at: datetime
    window_start: datetime
    window_end: datetime
    lat: float | None
    lon: float | None
    evidence: dict[str, Any]
    method: str
    status: str
    source: str
    status_note: str | None = None
    status_by: str | None = None
    status_at: datetime | None = None


class SearchHit(BaseModel):
    kind: Literal["vessel", "port"]
    id: int = Field(description="MMSI for vessels, port id for ports")
    label: str
    matched_field: str
    matched_value: str
    score: float
    last_seen: datetime | None = None
    vessel_class: VesselClass | None = None


StopEvent.model_rebuild()
VesselAnalytics.model_rebuild()
