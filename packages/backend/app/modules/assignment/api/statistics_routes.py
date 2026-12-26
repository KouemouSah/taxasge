"""
Statistics Routes - Analytics and Reporting for Assignment Module
Provides statistical insights and performance metrics

Author: Claude Code
Date: 2025-11-16
Version: 1.0 - Initial implementation
"""

from typing import List, Optional, Dict, Any
from uuid import UUID
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, status, Query
from pydantic import BaseModel

from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.users.models.user import UserResponse
from app.modules.assignment.models.assignment_history import AgentAssignmentStats
from app.modules.assignment.models.agent_workload import AgentPerformanceMetrics
from app.modules.assignment.repositories.assignment_repository import get_assignment_repository
from app.modules.assignment.repositories.workload_repository import get_workload_repository
from app.modules.assignment.api.supervisor_routes import resolve_supervision
from app.core.database import get_db_connection

# Permission middleware - use permission_required (dependency) instead of require_permission (decorator)
# The decorator requires permission_service in kwargs, the dependency handles it automatically
from app.modules.permissions.middleware import permission_required

import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/statistics", tags=["statistics"])


# ============================================================================
# REQUEST/RESPONSE SCHEMAS
# ============================================================================

class PerformanceTrendsResponse(BaseModel):
    """Performance trends over time"""
    period_start: datetime
    period_end: datetime
    granularity: str  # "daily", "weekly", "monthly"
    data_points: List[Dict[str, Any]]


# ============================================================================
# ACCESS HELPERS
# ============================================================================

async def _get_agent_profile_id_for_user(user_id: str, db) -> Optional[UUID]:
    """
    Get agent_profile_id from user_id.

    Migration 054: agent_profile_id is the primary identifier, not user_id.
    """
    query = """
        SELECT id FROM agent_profiles
        WHERE user_id = $1 AND is_active = true
    """
    result = await db.fetchrow(query, UUID(user_id))
    return result['id'] if result else None


async def _require_agent_stats_access(db, current_user: UserResponse, agent_profile_id: UUID) -> None:
    """Own figures, or those of an agent the caller supervises (entity scope
    and site, the supervisor routes' rule — P8-3b). Before, any supervisor of
    any entity read any agent's figures. Another agent's id answers
    AGENT_NOT_FOUND, so profile ids cannot be probed; a plain agent asking for
    someone else gets SUPERVISOR_REQUIRED."""
    own = await _get_agent_profile_id_for_user(current_user.id, db)
    if own is not None and str(own) == str(agent_profile_id):
        return
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    await sup.require_agent(db, agent_profile_id)


# ============================================================================
# ENDPOINTS - AGENT STATISTICS
# ============================================================================

@router.get("/agent/{agent_profile_id}", response_model=AgentAssignmentStats)
async def get_agent_statistics(
    agent_profile_id: UUID,
    period_days: int = Query(30, ge=1, le=365, description="Statistics period in days"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_performance"))
):
    """
    **Get comprehensive statistics for an agent**

    Permissions:
    - Requires: agents.view_performance

    Returns:
    - Total assignments (period)
    - Completed assignments
    - Avg processing time (hours)
    - Avg quality score (0-10)
    - Success rate (0-1)
    - Deadline compliance rate (0-1)
    - Breakdown by status
    - Breakdown by item_type

    Query Parameters:
    - period_days: Statistics period (default: 30, max: 365)

    Migration 053/054: Uses agent_profile_id instead of agent_id
    """

    await _require_agent_stats_access(db, current_user, agent_profile_id)

    assignment_repo = get_assignment_repository(db)

    try:
        stats = await assignment_repo.get_agent_stats(db, agent_profile_id, period_days)

        logger.info(
            f"Agent statistics loaded for {agent_profile_id} (period: {period_days} days) "
            f"by {current_user.email}"
        )

        return stats

    except Exception as e:
        logger.error(f"Error getting agent statistics: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get agent statistics"
        )


@router.get("/agent/{agent_profile_id}/performance", response_model=AgentPerformanceMetrics)
async def get_agent_performance(
    agent_profile_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_performance"))
):
    """
    **Get real-time performance metrics for an agent**

    Permissions:
    - Requires: agents.view_performance

    Returns:
    - Current workload metrics
    - Avg processing time
    - Quality score average
    - Success rate
    - Deadline compliance rate

    Note: This data comes from agent_workloads table (real-time)

    Migration 053/054: Uses agent_profile_id instead of agent_id
    """

    await _require_agent_stats_access(db, current_user, agent_profile_id)

    workload_repo = get_workload_repository(db)

    try:
        workload = await workload_repo.get_agent_workload(db, agent_profile_id)

        if not workload:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No workload data found for agent_profile {agent_profile_id}"
            )

        # Compute real metrics from agent_workflow_proficiency + assignments
        on_time_rate = await db.fetchval("""
            SELECT COALESCE(
                COUNT(*) FILTER (WHERE completed_at IS NOT NULL
                    AND deadline IS NOT NULL AND completed_at <= deadline) * 1.0
                / NULLIF(COUNT(*) FILTER (WHERE completed_at IS NOT NULL
                    AND deadline IS NOT NULL), 0),
                0.0
            )
            FROM assignments WHERE agent_profile_id = $1
              AND assigned_at >= NOW() - INTERVAL '30 days'
        """, agent_profile_id)

        # Rejection rate = 1.0 - success_rate (from agent_workloads, updated by feedback loop)
        rejection_rate = max(0.0, 1.0 - float(workload.success_rate or 0))

        # Quality score: composite from proficiency data (avg success × 0.6 + speed × 0.4)
        quality_row = await db.fetchrow("""
            SELECT AVG(success_rate) as avg_sr, AVG(avg_processing_hours) as avg_h
            FROM agent_workflow_proficiency WHERE agent_profile_id = $1
        """, agent_profile_id)
        if quality_row and quality_row['avg_sr'] is not None:
            quality_score = (
                float(quality_row['avg_sr']) / 100.0 * 0.6
                + max(0.0, 1.0 - float(quality_row['avg_h'] or 24) / 48.0) * 0.4
            ) * 10.0
        else:
            quality_score = 0.0

        # Convert to AgentPerformanceMetrics
        metrics = AgentPerformanceMetrics(
            agent_profile_id=workload.agent_profile_id,
            agent_name=workload.agent_name,
            period="current",
            declarations_processed=workload.current_assignments,
            average_time_to_complete_hours=workload.avg_processing_time_hours or 0.0,
            on_time_completion_rate=float(on_time_rate or 0.0),
            rejection_rate=rejection_rate,
            quality_score=round(quality_score, 2),
        )

        logger.info(
            f"Agent performance metrics loaded for {agent_profile_id} by {current_user.email}"
        )

        return metrics

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting agent performance: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get agent performance metrics"
        )


@router.get("/agent/{agent_profile_id}/trends", response_model=PerformanceTrendsResponse)
async def get_agent_trends(
    agent_profile_id: UUID,
    period_days: int = Query(30, ge=7, le=180, description="Trend period in days"),
    granularity: str = Query("daily", pattern="^(daily|weekly)$"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_performance"))
):
    """
    **Get performance trends for an agent over time**

    Permissions:
    - Requires: agents.view_performance

    Returns:
    - Time-series data of performance metrics
    - Granularity: daily or weekly
    - Includes: completions, quality, processing time

    Query Parameters:
    - period_days: Trend period (default: 30, min: 7, max: 180)
    - granularity: "daily" or "weekly" (default: daily)

    Migration 053/054: Uses agent_profile_id instead of agent_id
    """

    await _require_agent_stats_access(db, current_user, agent_profile_id)

    period_start = datetime.now(timezone.utc) - timedelta(days=period_days)
    period_end = datetime.now(timezone.utc)

    # Real time-series query from assignments + service_requests
    trunc_unit = 'day' if granularity == 'daily' else 'week'
    trend_rows = await db.fetch("""
        SELECT
            date_trunc($3::text, a.completed_at) AS period,
            COUNT(*) AS processed,
            COUNT(*) FILTER (WHERE sr.status IN ('approved', 'completed')) AS approved,
            COUNT(*) FILTER (WHERE sr.status = 'rejected') AS rejected,
            COALESCE(AVG(EXTRACT(EPOCH FROM (a.completed_at - a.assigned_at)) / 3600), 0)
                AS avg_processing_hours,
            COALESCE(
                COUNT(*) FILTER (WHERE a.deadline IS NOT NULL
                    AND a.completed_at <= a.deadline) * 100.0
                / NULLIF(COUNT(*) FILTER (WHERE a.deadline IS NOT NULL), 0), 100
            ) AS sla_compliance_pct
        FROM assignments a
        LEFT JOIN service_requests sr ON sr.id::text = a.item_id
        WHERE a.agent_profile_id = $1
          AND a.completed_at >= $2
          AND a.completed_at IS NOT NULL
        GROUP BY date_trunc($3::text, a.completed_at)
        ORDER BY period
    """, agent_profile_id, period_start, trunc_unit)

    data_points = [
        {
            "period": str(row["period"].date()) if row["period"] else "",
            "processed": row["processed"],
            "approved": row["approved"],
            "rejected": row["rejected"],
            "avg_processing_hours": round(float(row["avg_processing_hours"]), 1),
            "sla_compliance_pct": round(float(row["sla_compliance_pct"]), 1),
        }
        for row in trend_rows
    ]

    response = PerformanceTrendsResponse(
        period_start=period_start,
        period_end=period_end,
        granularity=granularity,
        data_points=data_points,
    )

    logger.info(
        f"Agent trends loaded for {agent_profile_id} (period: {period_days} days, granularity: {granularity}) "
        f"by {current_user.email}"
    )

    return response


# ============================================================================
# ENDPOINTS - SUPERVISOR STATISTICS
# ============================================================================

@router.get("/supervisor/{supervisor_profile_id}")
async def get_supervisor_statistics(
    supervisor_profile_id: UUID,
    period_days: int = Query(30, ge=1, le=365, description="Statistics period in days"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("dashboard.view"))
):
    """
    **Get statistics for a supervisor**

    Permissions:
    - Requires: dashboard.view

    Returns:
    - Total assignments created (manual)
    - Total reassignments
    - Team size
    - Team assignments

    Query Parameters:
    - period_days: Statistics period (default: 30, max: 365)

    Migration 054: Uses supervisor_profile_id (agent_profile with is_supervisor=true)
    """

    # Authorization check - compare agent_profile_ids
    is_admin = current_user.role == "admin"
    user_agent_profile_id = await _get_agent_profile_id_for_user(current_user.id, db)
    is_own_stats = user_agent_profile_id and str(supervisor_profile_id) == str(user_agent_profile_id)

    if not (is_own_stats or is_admin):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You can only view your own statistics"
        )

    try:
        # Use repository method instead of inline SQL (Architecture 3-tier)
        assignment_repo = get_assignment_repository(db)
        stats = await assignment_repo.get_supervisor_stats(db, supervisor_profile_id, period_days)

        logger.info(
            f"Supervisor statistics loaded for {supervisor_profile_id} (period: {period_days} days) "
            f"by {current_user.email}"
        )

        return stats

    except Exception as e:
        logger.error(f"Error getting supervisor statistics: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get supervisor statistics"
        )
