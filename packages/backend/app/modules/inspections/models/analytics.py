"""Inspection Analytics Models — Pydantic v2 models for analytics endpoints."""

from datetime import date
from decimal import Decimal
from typing import Dict, List, Optional
from uuid import UUID

from pydantic import BaseModel, Field, field_validator


# ============================================================
# Request Models
# ============================================================

class AnalyticsDateRange(BaseModel):
    """Date range filter with granularity for trend analytics."""
    date_from: Optional[date] = None
    date_to: Optional[date] = None
    granularity: str = Field("weekly", pattern="^(daily|weekly|monthly)$")

    @field_validator("date_to")
    @classmethod
    def validate_date_range(cls, v, info):
        date_from = info.data.get("date_from")
        if v and date_from and v < date_from:
            raise ValueError("date_to must be after date_from")
        return v


class CompareRequest(BaseModel):
    """Compare agents, zones, or time periods side by side."""
    compare_type: str = Field(..., pattern="^(agents|zones|periods)$")
    ids: List[str] = Field(..., min_length=2, max_length=2)
    date_from: Optional[date] = None
    date_to: Optional[date] = None

    @field_validator("date_to")
    @classmethod
    def validate_date_range(cls, v, info):
        date_from = info.data.get("date_from")
        if v and date_from and v < date_from:
            raise ValueError("date_to must be after date_from")
        return v


# ============================================================
# Response Models — Agent Performance
# ============================================================

class AgentPerformanceItem(BaseModel):
    """Single agent performance metrics."""
    model_config = {"from_attributes": True}

    agent_id: UUID
    agent_name: str
    entity_code: str
    inspections_total: int = 0
    conforme: int = 0
    non_conforme: int = 0
    conformity_rate: float = 0.0
    collections_count: int = 0
    collected_amount: Decimal = Decimal("0")
    med_count: int = 0
    seal_count: int = 0
    avg_duration_minutes: Optional[float] = None
    zones_covered: int = 0
    days_active: int = 0


class AgentPerformanceResponse(BaseModel):
    """Paginated agent performance list."""
    items: List[AgentPerformanceItem]
    total: int
    period_start: date
    period_end: date


class AgentDetailResponse(AgentPerformanceItem):
    """Extended agent performance with breakdown details."""
    recent_inspections: List[Dict] = []
    zone_breakdown: List[Dict] = []
    weekly_trend: List[Dict] = []


# ============================================================
# Response Models — Zone Analytics
# ============================================================

class ZoneAnalyticsItem(BaseModel):
    """Single zone analytics metrics."""
    model_config = {"from_attributes": True}

    zone_id: Optional[UUID] = None
    zone_code: str
    zone_name: str
    zone_tier: str
    inspections: int = 0
    conforme: int = 0
    non_conforme: int = 0
    conformity_rate: float = 0.0
    collections: int = 0
    collected_amount: Decimal = Decimal("0")
    med_count: int = 0
    seal_count: int = 0
    agents_active: int = 0
    avg_duration_minutes: Optional[float] = None
    days_since_last_inspection: Optional[int] = None
    coverage_status: str = Field("ok", pattern="^(ok|warning|critical)$")


class ZoneAnalyticsResponse(BaseModel):
    """Zone analytics summary."""
    items: List[ZoneAnalyticsItem]
    total_zones: int
    covered_zones: int
    stale_zones: int


# ============================================================
# Response Models — Trends
# ============================================================

class TrendPoint(BaseModel):
    """Single data point in a time series trend."""
    model_config = {"from_attributes": True}

    period: str
    period_start: date
    inspections: int = 0
    conforme: int = 0
    non_conforme: int = 0
    conformity_rate: float = 0.0
    collections: int = 0
    collected_amount: Decimal = Decimal("0")
    med_count: int = 0
    seal_count: int = 0


class TrendResponse(BaseModel):
    """Time series trend data."""
    data: List[TrendPoint]
    granularity: str
    date_from: date
    date_to: date


# ============================================================
# Response Models — Comparison
# ============================================================

class CompareItem(BaseModel):
    """Single item in a comparison."""
    model_config = {"from_attributes": True}

    label: str
    inspections: int = 0
    conforme: int = 0
    non_conforme: int = 0
    conformity_rate: float = 0.0
    collections: int = 0
    collected_amount: Decimal = Decimal("0")
    med_count: int = 0
    seal_count: int = 0


class CompareResponse(BaseModel):
    """Side-by-side comparison result."""
    compare_type: str
    items: List[CompareItem]
    date_from: date
    date_to: date


# ============================================================
# Response Models — Priority Zones
# ============================================================

class PriorityZoneItem(BaseModel):
    """Zone prioritized for next inspection round."""
    model_config = {"from_attributes": True}

    zone_id: Optional[UUID] = None
    zone_code: str
    zone_name: str
    zone_tier: str
    days_since_last_inspection: int = 0
    pending_obligations: int = 0
    pending_amount: Decimal = Decimal("0")
    priority_score: float = 0.0
    recommended_agents: int = 0


class PriorityZonesResponse(BaseModel):
    """Prioritized zones list."""
    items: List[PriorityZoneItem]
    total: int


# ============================================================
# Phase M6 — field control statistics / mission reports
# ============================================================

class FieldInspectionAggregate(BaseModel):
    """One aggregate over field_inspections (summary, agent, site, mission)."""
    inspections: int = 0
    conforme: int = 0
    non_conforme: int = 0
    in_progress: int = 0
    med_issued: int = 0
    med_settled: int = 0
    seals_proposed: int = 0
    seals_applied: int = 0
    off_site: int = 0
    off_site_unreviewed: int = 0
    photo_required: int = 0
    photo_ok: int = 0
    collections: int = 0
    collected_amount: float = 0


class FieldKpis(BaseModel):
    """Rates in [0, 1] derived from an aggregate."""
    off_site_rate: float = 0
    evidence_coverage: float = 1
    med_conversion_rate: float = 0
    seal_rate: float = 0
    non_conformity_rate: float = 0


class TargetSummary(BaseModel):
    """Planned companies (mission_targets); missed includes replanned."""
    total: int = 0
    due: int = 0
    visited: int = 0
    missed: int = 0
    pending: int = 0
    completion_rate: float = 0


class FieldCashSummary(BaseModel):
    """Field cash sessions (phase E): counted by the site supervisor."""
    sessions: int = 0
    payments: int = 0
    expected_cash: float = 0
    booked_cash: float = 0
    unremitted: int = 0
    with_variance: int = 0
    avg_remittance_hours: Optional[float] = None
    max_remittance_hours: Optional[float] = None


class MissionCounts(BaseModel):
    total: int = 0
    completed: int = 0
    cancelled: int = 0
    open: int = 0


class AgentFieldStats(FieldInspectionAggregate):
    agent_id: str
    agent_name: Optional[str] = None
    agent_status: Optional[str] = None
    target_inspections: Optional[int] = None
    targets: TargetSummary = TargetSummary()
    kpis: FieldKpis = FieldKpis()


class SiteFieldStats(FieldInspectionAggregate):
    entity_location_id: Optional[str] = None
    site_name: Optional[str] = None
    kpis: FieldKpis = FieldKpis()


class CoverageSummary(BaseModel):
    site: Dict[str, Optional[str]] = {}
    coverage_days: int = 365
    licences_total: int = 0
    licences_covered: int = 0
    licences_never_inspected: int = 0
    coverage_rate: float = 0
    high_risk: int = 0


class FieldStatsResponse(BaseModel):
    """GET /inspections/analytics/mission-stats"""
    period: Dict[str, str]
    entity_location_id: Optional[str] = None
    summary: FieldInspectionAggregate
    kpis: FieldKpis
    missions: MissionCounts
    targets: TargetSummary
    field_cash: FieldCashSummary
    coverage: Optional[CoverageSummary] = None
    agents: List[AgentFieldStats] = []
    agents_total: int = 0
    page: int = 1
    page_size: int = 50
    sites: List[SiteFieldStats] = []


class MissionFieldStatsResponse(BaseModel):
    """GET /inspections/missions/{id}/stats"""
    mission_id: str
    mission_date: Optional[str] = None
    status: Optional[str] = None
    site_name: Optional[str] = None
    summary: FieldInspectionAggregate
    kpis: FieldKpis
    targets: TargetSummary
    agents: List[AgentFieldStats] = []
    field_cash: FieldCashSummary
    generated_at: str
