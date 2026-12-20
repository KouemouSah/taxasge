"""Inspection Analytics Routes — API endpoints for analytics dashboards.

Prefix: /api/v1/inspections/analytics

6 endpoints for supervisor analytics (agent performance, zones, trends, compare, priority).
Rate-limited: 20 requests/minute per user (A04: expensive aggregation queries).
"""

import logging
from typing import Optional
from uuid import UUID
from datetime import date

from fastapi import APIRouter, HTTPException, Depends, Query

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.users.models.user import UserResponse
from app.modules.permissions.middleware.permission_middleware import (
    permission_required,
)
from app.modules.inspections.models.analytics import (
    AgentPerformanceResponse,
    AgentDetailResponse,
    ZoneAnalyticsResponse,
    TrendResponse,
    CompareResponse,
    PriorityZonesResponse,
    FieldStatsResponse,
)
from app.modules.inspections.services.analytics_service import (
    AnalyticsService,
)
from app.modules.inspections.services.field_scope import to_http, user_lang

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inspections/analytics", tags=["Inspection Analytics"])


# ============================================================
# Agent Performance
# ============================================================


@router.get("/agents")
async def get_agent_performance(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    entity_location_id: Optional[UUID] = Query(None, description="Site (main-office supervisor)"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_analytics")),
):
    """Get agent performance list with metrics (supervisor-only)."""
    # A04: Rate limit expensive analytics queries
    from app.core.cache import check_rate_limit
    allowed, _ = await check_rate_limit(
        current_user.id, "/inspections/analytics", max_requests=20, window_seconds=60,
    )
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded for analytics")

    try:
        result = await AnalyticsService.get_agent_performance(
            db, UUID(current_user.id), date_from, date_to, page, page_size,
            location_id=entity_location_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return AgentPerformanceResponse(**result)


@router.get("/agents/{agent_id}")
async def get_agent_detail(
    agent_id: UUID,
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_analytics")),
):
    """Get detailed performance breakdown for a single agent."""
    try:
        result = await AnalyticsService.get_agent_detail(
            db, UUID(current_user.id), agent_id, date_from, date_to,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return AgentDetailResponse(**result)


# ============================================================
# Zone Analytics
# ============================================================


@router.get("/zones")
async def get_zone_analytics(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    entity_location_id: Optional[UUID] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_analytics")),
):
    """Get zone-level analytics with conformity rates and coverage status."""
    try:
        result = await AnalyticsService.get_zone_analytics(
            db, UUID(current_user.id), date_from, date_to,
            location_id=entity_location_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return ZoneAnalyticsResponse(**result)


# ============================================================
# Trends
# ============================================================


@router.get("/trends")
async def get_trends(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    granularity: str = Query("weekly", pattern="^(daily|weekly|monthly)$"),
    entity_location_id: Optional[UUID] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_analytics")),
):
    """Get time series trend data (daily/weekly/monthly)."""
    try:
        result = await AnalyticsService.get_trends(
            db, UUID(current_user.id), date_from, date_to, granularity,
            location_id=entity_location_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return TrendResponse(**result)


# ============================================================
# Comparison
# ============================================================


@router.get("/compare")
async def get_comparison(
    compare_type: str = Query(..., pattern="^(agents|zones|periods)$"),
    id1: str = Query(...),
    id2: str = Query(...),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_analytics")),
):
    """Compare two agents, zones, or time periods side by side."""
    try:
        result = await AnalyticsService.get_comparison(
            db, UUID(current_user.id), compare_type, [id1, id2],
            date_from, date_to,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return CompareResponse(**result)


# ============================================================
# Priority Zones
# ============================================================


@router.get("/priority-zones")
async def get_priority_zones(
    limit: int = Query(20, ge=1, le=100),
    entity_location_id: Optional[UUID] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_analytics")),
):
    """Get priority zones ranked by inspection urgency."""
    try:
        result = await AnalyticsService.get_priority_zones(
            db, UUID(current_user.id), limit, location_id=entity_location_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return PriorityZonesResponse(**result)


# ============================================================
# Mission Analytics
# ============================================================


@router.get("/missions")
async def get_mission_analytics(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    entity_location_id: Optional[UUID] = Query(None, description="Filter by site"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_analytics")),
):
    """Mission analytics: KPIs, trends, top agents, stale zones."""
    from datetime import timedelta
    from app.modules.inspections.services.inspection_service import InspectionService
    from app.modules.inspections.repositories.mission_repository import MissionRepository

    try:
        ctx = await InspectionService.resolve_inspector_context(
            db, UUID(current_user.id),
        )
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if not ctx.get("is_supervisor"):
        from app.modules.inspections.services.field_scope import FieldScopeError
        raise to_http(FieldScopeError("SUPERVISOR_ONLY"), user_lang(current_user))

    # Defaults: last 8 weeks
    _date_to = date_to or date.today()
    _date_from = date_from or (_date_to - timedelta(weeks=8))

    # Site scope — same rule as every field route; a site-bound caller
    # asking for another site is refused (it used to be honoured).
    from app.modules.inspections.services.field_scope import (
        FieldError, location_filter, to_http, user_lang,
    )
    try:
        loc = location_filter(ctx, entity_location_id)
    except FieldError as e:
        raise to_http(e, user_lang(current_user))

    result = await MissionRepository.get_mission_analytics(
        db, ctx["entity_id"], _date_from, _date_to,
        entity_location_id=loc,
    )
    return result


# ============================================================
# Phase M6 — field control statistics (missions, targets, evidence, cash)
# ============================================================


async def _stats_ctx(db, current_user):
    from app.modules.inspections.services.inspection_service import InspectionService
    try:
        return await InspectionService.resolve_inspector_context(db, UUID(current_user.id))
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))


def _stats_period(date_from: Optional[date], date_to: Optional[date]):
    from datetime import timedelta
    d_to = date_to or date.today()
    return date_from or (d_to - timedelta(days=29)), d_to


@router.get("/mission-stats", response_model=FieldStatsResponse)
async def get_field_stats(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    entity_location_id: Optional[UUID] = Query(None, description="Site (main-office supervisor)"),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=100),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_analytics")),
):
    """Planned vs visited companies, outcomes, off-site visits, photo
    evidence, MED conversion, seals, field cash and licence coverage of the
    caller's scope; per agent (paginated) and per site (main office)."""
    from app.core.cache import check_rate_limit
    from app.modules.inspections.services.mission_stats_service import MissionStatsService

    allowed, _ = await check_rate_limit(
        current_user.id, "/inspections/analytics", max_requests=20, window_seconds=60,
    )
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded for analytics")
    ctx = await _stats_ctx(db, current_user)
    d_from, d_to = _stats_period(date_from, date_to)
    try:
        return await MissionStatsService.period_stats(
            db, ctx, d_from, d_to, location_id=entity_location_id,
            page=page, page_size=page_size,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


STATS_CSV_MAX_AGENTS = 1000


@router.get("/mission-stats/export")
async def export_field_stats_csv(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    entity_location_id: Optional[UUID] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.export")),
):
    """Per-agent field statistics as CSV (UTF-8 BOM, ';', formulas
    neutralised), same scope and figures as the statistics tab."""
    from fastapi.responses import Response
    from app.core.cache import check_rate_limit
    from app.modules.inspections.services.mission_stats_service import MissionStatsService
    from app.modules.inspections.services.export_service import field_stats_csv

    allowed, _ = await check_rate_limit(
        current_user.id, "/inspections/export", max_requests=5, window_seconds=60,
    )
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded for export")
    ctx = await _stats_ctx(db, current_user)
    d_from, d_to = _stats_period(date_from, date_to)
    agents: list = []
    try:
        page, data = 1, None
        while len(agents) < STATS_CSV_MAX_AGENTS:
            data = await MissionStatsService.period_stats(
                db, ctx, d_from, d_to, location_id=entity_location_id,
                page=page, page_size=100, with_coverage=False,
            )
            agents.extend(data["agents"])
            if len(agents) >= data["agents_total"] or not data["agents"]:
                break
            page += 1
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    content = field_stats_csv(agents[:STATS_CSV_MAX_AGENTS], data["summary"] if data else {})
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="field_stats_{d_from}_{d_to}.csv"'},
    )
