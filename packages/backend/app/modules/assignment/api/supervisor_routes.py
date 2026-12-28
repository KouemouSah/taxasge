"""
Supervisor Routes - Dashboard and Management for Supervisors
Handles supervisor operations: dashboard, team management, rules management

Author: Claude Code
Date: 2025-11-16
Version: 1.0 - Initial implementation
"""

import hashlib
from dataclasses import dataclass
from typing import List, Literal, Optional, Dict, Any
from uuid import UUID
from datetime import datetime, timedelta
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status, Query
from pydantic import BaseModel, Field

from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.users.models.user import UserResponse
from app.modules.assignment.models.assignment_history import (
    AgentAssignmentStats,
)
from app.modules.assignment.models.assignment_rule import (
    AssignmentRule,
    AssignmentRuleCreate,
    AssignmentRuleUpdate,
    RuleStatus
)
from app.modules.assignment.models.agent_workload import (
    WorkloadBalanceReport,
    AgentCapacityForecast
)
from app.modules.assignment.repositories.assignment_repository import (
    get_assignment_repository
)
from app.modules.assignment.repositories.workload_repository import (
    get_workload_repository
)
from app.modules.assignment.repositories.rules_repository import (
    get_rules_repository
)
from app.core.agent_scope import NO_SITE, AgentScope, agent_handles, resolve_agent_scope
from app.core.database import get_db_connection
from app.core.cache import get_cache

# Permission middleware - use permission_required dependency instead of decorator
from app.modules.assignment.services.assignment_scope import require_assignment_scope
from app.modules.assignment.services.workload_rebalance_service import rebalance_entity_workload
from app.modules.service_requests.services.escalation_sla_service import (
    ESCALATION_SLA_ESCALATION_HOURS, ESCALATION_SLA_EXPIRATION_HOURS, ESCALATION_SLA_WARNING_HOURS,
)
from app.modules.permissions.middleware import permission_required
from app.modules.permissions.services.permission_service import PermissionService, get_permission_service
from app.core.errors import TranslatedException, ErrorCode

import logging
from app.config import get_settings
from app.modules.service_requests.services import request_transitions as transitions
from app.modules.service_requests.services.decision_effects import DecisionEffects

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/supervisor", tags=["supervisor"])


# ============================================================================
# AGENT CONTEXT HELPER (Migration 048 - Unified agent role)
# ============================================================================

async def get_agent_context(user_id: str, db) -> Dict[str, Any]:
    """
    Get agent context from agent_profiles table.

    Returns:
        dict with keys:
        - is_supervisor: bool
        - agent_type: 'ministry_agent' or 'entity_agent'
        - ministry_id: int or None (for ministry_agent)
        - entity_id: UUID or None (for entity_agent)
        - entity_type: 'ministry' or 'entity' (derived from agent_type)
        - ministry_code: str or None (from ministries table)
    """
    query = """
        SELECT
            ap.is_supervisor,
            ap.agent_type,
            ap.ministry_id,
            ap.entity_id,
            ap.entity_location_id,
            m.ministry_code,
            COALESCE(el.is_main_office, false) AS is_main_office,
            e.code AS entity_code
        FROM agent_profiles ap
        LEFT JOIN ministries m ON ap.ministry_id = m.id
        LEFT JOIN entity_locations el ON el.id = ap.entity_location_id
        LEFT JOIN entities e ON e.id = ap.entity_id
        WHERE ap.user_id = $1 AND ap.is_active = true
    """
    result = await db.fetchrow(query, user_id)

    if not result:
        return {
            "is_supervisor": False,
            "agent_type": None,
            "ministry_id": None,
            "entity_id": None,
            "entity_type": None,
            "ministry_code": None,
            "entity_location_id": None,
            "is_main_office": False,
        }

    # entity_type is derived directly from agent_type
    agent_type = result.get("agent_type")
    entity_type = "ministry" if agent_type == "ministry_agent" else "entity"

    return {
        "is_supervisor": result.get("is_supervisor", False),
        "agent_type": agent_type,
        "ministry_id": result.get("ministry_id"),
        "entity_id": result.get("entity_id"),
        "entity_type": entity_type,
        "ministry_code": result.get("ministry_code"),
        "entity_location_id": result.get("entity_location_id"),
        "is_main_office": result.get("is_main_office", False),
        "entity_code": result.get("entity_code", ""),
    }


_CITY_SCOPED_ENTITIES = frozenset({"AYUNTAMIENTO", "CAMARA_COMERCIO"})
_NO_SITE = NO_SITE  # matches no entity_locations row


def _get_effective_location_id(agent_ctx: Dict[str, Any], explicit_location_id: Optional[str] = None) -> Optional[str]:
    """
    Resolve effective entity_location_id for site-scoping.

    Rules:
    - AYUNTAMIENTO / CAMARA_COMERCIO: ALWAYS forced to own site (city jurisdiction),
      _NO_SITE (matches nothing) when the profile has none
    - Non-main-office supervisor: ALWAYS auto-scoped to their own site
    - Main-office supervisor (national entities): use explicit param if provided, otherwise None (= all sites)
    - Admin: use explicit param if provided, otherwise None (= all sites)
    """
    CITY_SCOPED = _CITY_SCOPED_ENTITIES
    sup_location_id = agent_ctx.get("entity_location_id")
    sup_is_main = agent_ctx.get("is_main_office", False)
    entity_code = agent_ctx.get("entity_code", "")

    # City-scoped entities: ALWAYS forced to own site; without a site, none
    # (fail closed: a city jurisdiction never means every site)
    if entity_code in CITY_SCOPED:
        return str(sup_location_id) if sup_location_id else _NO_SITE

    if sup_location_id and not sup_is_main:
        # Site supervisor: forced to their own location
        return str(sup_location_id)

    # Main-office or admin: optional explicit filter
    return explicit_location_id or None


_ADMIN_CTX: Dict[str, Any] = {
    "is_supervisor": True, "agent_type": None, "ministry_id": None, "entity_id": None,
    "entity_type": None, "ministry_code": None, "entity_location_id": None,
    "is_main_office": False, "entity_code": "",
}


@dataclass(frozen=True)
class Supervision:
    """What the caller supervises (P8-3).

    The entity scope is app/core/agent_scope's: own entity and its child
    entities, every entity of the ministry for a ministry agent, unrestricted
    for an admin, EMPTY without an active agent profile (fail closed). Before,
    each route compared agent_profiles.entity_id for equality: child entities
    were refused, and a caller without entity_id (ministry agent, profile-less
    account holding the permission) got the data of every entity.

    Site: a site supervisor (not main office) and a supervisor of a city-scoped
    entity are held to their site (_get_effective_location_id, the dashboard's
    rule): requests of that site only, agents of that site or without a site.
    """

    scope: AgentScope
    ctx: Dict[str, Any]
    entity_ids: Optional[List[UUID]]  # entities of the scope; None = admin (no filter)
    location_id: Optional[str] = None  # forced site; None = every site of the scope

    @property
    def is_admin(self) -> bool:
        return self.scope.is_admin

    @property
    def is_supervisor(self) -> bool:
        return self.is_admin or bool(self.ctx.get("is_supervisor"))

    def require_supervisor(self) -> None:
        if not self.is_supervisor:
            raise TranslatedException(ErrorCode.SUPERVISOR_REQUIRED)

    @property
    def workflow_codes(self) -> Optional[List[str]]:
        """Workflows of the scope (None = admin), for queries keyed by workflow only."""
        return None if self.is_admin else sorted(self.scope.workflow_codes)

    @property
    def cache_key(self) -> str:
        """Cache partition: one per distinct scope (a shared 'global' key served
        an admin's figures to ministry supervisors and the reverse)."""
        if self.is_admin:
            return "admin"
        digest = hashlib.sha256(",".join(sorted(self.scope.entity_codes)).encode()).hexdigest()
        return f"scope-{digest[:16]}"

    def request_condition(self, alias: str, params: list) -> str:
        """SQL condition "request in scope" (entity OR workflow, the agent_scope
        rule); appends its two parameters to ``params``."""
        if self.is_admin:
            return "TRUE"
        params.append(sorted(self.scope.entity_codes))
        params.append(sorted(self.scope.workflow_codes))
        n = len(params)
        sql = f"({alias}.entity_code = ANY(${n - 1}::text[]) OR {alias}.workflow_code = ANY(${n}::text[]))"
        if self.location_id:
            params.append(self.location_id)
            sql += f" AND {alias}.entity_location_id = ${len(params)}::uuid"
        return sql

    def agent_condition(self, alias: str, params: list) -> str:
        """SQL condition "agent profile in scope"; appends its parameter."""
        if self.entity_ids is None:
            return "TRUE"
        params.append(self.entity_ids)
        sql = f"{alias}.entity_id = ANY(${len(params)}::uuid[])"
        if self.location_id:
            params.append(self.location_id)
            sql += f" AND {alias}.entity_location_id = ${len(params)}::uuid"
        return sql

    def allows_site(self, location_id) -> bool:
        """A record of this site (or any site when the caller is not held to one)."""
        return not self.location_id or (location_id is not None and str(location_id) == self.location_id)

    def allows_agent_site(self, location_id, *, as_target: bool = False) -> bool:
        """An agent of this site. One without a site (main office, all sites)
        may receive a file of this site (as_target), but their data (stats,
        assignments of every site) is not readable from a site."""
        if not self.location_id:
            return True
        if location_id is None:
            return as_target
        return str(location_id) == self.location_id

    async def require_request(self, db, request_id) -> None:
        """404 unless the service request is in scope (an admin is left to the
        transition, which answers 404 for an unknown id)."""
        if not self.is_admin:
            await self.require_request_of(
                db, "SELECT entity_code, workflow_code, entity_location_id FROM service_requests WHERE id = $1::uuid",
                request_id, not_found="Service request not found",
            )

    async def require_request_of(self, db, sql: str, object_id, not_found: str) -> None:
        """404 unless ``sql`` resolves ``object_id`` to a row in scope (entity or
        workflow, and the site when held to one)."""
        try:
            key = str(UUID(str(object_id)))
        except (ValueError, TypeError):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found)
        row = await db.fetchrow(sql, key)
        if (not row or not self.scope.allows_request(row["entity_code"], row["workflow_code"])
                or not self.allows_site(row["entity_location_id"])):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found)

    async def require_assignments(self, db, assignment_ids) -> None:
        """404 unless every assignment is within the caller's site: its agent
        of that site and, for a service request, the request of that site
        (entities are checked by require_assignment_scope)."""
        if not self.location_id:
            return
        ids = list({str(a) for a in assignment_ids})
        rows = await db.fetch(
            """
            SELECT a.id, ap.entity_location_id AS agent_site,
                   sr.id IS NOT NULL AS is_request, sr.entity_location_id AS request_site
            FROM assignments a
            JOIN agent_profiles ap ON ap.id = a.agent_profile_id
            LEFT JOIN service_requests sr ON sr.id = a.item_id  -- by id: item_type is free text
            WHERE a.id = ANY($1::uuid[])
            """,
            ids,
        )
        if len(rows) != len(ids) or any(
            not self.allows_agent_site(r["agent_site"])
            or (r["is_request"] and not self.allows_site(r["request_site"]))
            for r in rows
        ):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")

    async def require_agent(self, db, agent_profile_id, *, as_target: bool = False) -> None:
        """AGENT_NOT_FOUND unless the active agent profile is in scope (an
        out-of-scope agent answers the same, so ids cannot be probed)."""
        row = await db.fetchrow(
            """
            SELECT e.code AS entity_code, ap.entity_location_id FROM agent_profiles ap
            LEFT JOIN entities e ON e.id = ap.entity_id
            WHERE ap.id = $1::uuid AND ap.is_active = true
            """,
            str(agent_profile_id),
        )
        if (not row or not self.scope.allows_entity(row["entity_code"])
                or not self.allows_agent_site(row["entity_location_id"], as_target=as_target)):
            raise TranslatedException(ErrorCode.AGENT_NOT_FOUND)


async def resolve_supervision(db, current_user) -> Supervision:
    scope = await resolve_agent_scope(db, current_user)
    if scope.is_admin:
        return Supervision(scope, dict(_ADMIN_CTX), None)
    ctx = await get_agent_context(current_user.id, db)
    rows = await db.fetch(
        "SELECT id FROM entities WHERE code = ANY($1::text[])", sorted(scope.entity_codes)
    )
    return Supervision(scope, ctx, [r["id"] for r in rows], _get_effective_location_id(ctx))


async def target_handles_request(db, target: "transitions.AgentRef", request_id) -> bool:
    """Whether the target agent's own scope covers the request: assigned a file
    outside it, they could not open it (agent routes answer 404 outside their
    scope) and it would sit with them until the SLA expires."""
    row = await db.fetchrow(
        """
        SELECT sr.entity_code, sr.workflow_code, sr.entity_location_id,
               ap.entity_location_id AS agent_location_id
        FROM service_requests sr
        LEFT JOIN agent_profiles ap ON ap.id = $2::uuid
        WHERE sr.id = $1::uuid
        """,
        str(request_id), str(target.profile_id),
    )
    if not row:
        return False
    return await agent_handles(db, row, row["agent_location_id"], target.user_id)


async def require_target_handles(db, target: "transitions.AgentRef", request_id) -> None:
    if not await target_handles_request(db, target, request_id):
        raise TranslatedException(ErrorCode.TARGET_AGENT_OUT_OF_SCOPE)


# ============================================================================
# REQUEST/RESPONSE SCHEMAS
# ============================================================================

class DashboardTeamStats(BaseModel):
    activeAgents: int = 0
    totalAgents: int = 0
    utilizationRate: float = 0.0

class DashboardEscalationStats(BaseModel):
    pending: int = 0
    resolvedToday: int = 0
    avgResolutionTime: float = 0.0

class DashboardAssignmentStats(BaseModel):
    pending: int = 0
    inProgress: int = 0
    completedToday: int = 0

class DashboardPerformanceStats(BaseModel):
    avgResponseTime: float = 0.0
    slaCompliance: float = 0.0
    qualityScore: float = 0.0

class DashboardResponse(BaseModel):
    """Supervisor dashboard data — aligned with frontend SupervisorDashboardStats"""
    team: DashboardTeamStats
    escalations: DashboardEscalationStats
    assignments: DashboardAssignmentStats
    performance: DashboardPerformanceStats


class AgentListItem(BaseModel):
    """Agent item in list - aligned with agent_profiles table (Migration 054)"""
    agent_profile_id: UUID  # Primary identifier from agent_profiles
    agent_id: Optional[UUID] = None  # DEPRECATED: user_id, kept for backward compatibility
    agent_name: str
    agent_email: str
    current_assignments: int
    capacity_percentage: float
    workload_status: str
    availability: str
    specializations: Optional[List[str]]
    avg_processing_time_hours: Optional[float]
    success_rate: float


class RuleEffectivenessItem(BaseModel):
    """Rule effectiveness metrics"""
    rule_id: UUID
    rule_name: str
    priority: int
    times_applied: int
    times_matched: int
    success_rate: float
    effectiveness_score: float
    application_rate: float
    last_applied_at: Optional[datetime]


class WorkloadBalanceResponse(BaseModel):
    """Workload balance report"""
    report: WorkloadBalanceReport
    agents: List[AgentListItem]
    recommendations: List[Dict[str, str]]


class PaginatedRulesResponse(BaseModel):
    """Paginated assignment rules response"""
    items: List[AssignmentRule]
    total: int
    page: int
    page_size: int


class PaginatedProficiencyResponse(BaseModel):
    """Paginated proficiency overview response"""
    items: List[Dict[str, Any]]
    total: int
    page: int
    page_size: int


# ============================================================================
# AUTHORIZATION HELPERS
# ============================================================================
# Note: Authorization is now handled via @require_permission decorators
# and agent context from agent_profiles table


# ============================================================================
# ENDPOINTS - DASHBOARD
# ============================================================================

@router.get("/dashboard", response_model=DashboardResponse)
async def get_dashboard(
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("dashboard.view"))
):
    """
    **Get supervisor dashboard with real-time metrics**

    Permissions:
    - Requires: dashboard.view

    Returns:
    - Summary statistics (total agents, assignments, pending, overdue)
    - Pending assignments (top 10)
    - Overdue assignments
    - Agent workloads (all agents under supervision)
    - Recent assignments (last 20)
    - Performance alerts (agents at risk)

    Dashboard Data:
    - Scoped to supervisor's entity (department or ministry)
    - Real-time from PostgreSQL views
    - Cached for 30 seconds for performance

    Migration 048: Uses agent_profiles for context instead of deprecated roles
    """

    # Resolve scope: which entities / workflow_codes this supervisor manages
    sup = await resolve_supervision(db, current_user)
    agent_ctx = sup.ctx
    wf_scope = sup.workflow_codes
    # wf_scope = None → admin (no filter) | [] → empty scope | [...] → scoped

    # Site-scoping for non-main-office supervisors
    effective_location = _get_effective_location_id(agent_ctx)

    # --- Cache lookup (30s TTL per scope+location) ---
    cache = get_cache()
    loc_key = effective_location or "all"
    cache_key = f"supervisor:dashboard:{sup.cache_key}:{loc_key}"
    cached = await cache.get(cache_key)
    if cached:
        return DashboardResponse(**cached)

    settings = get_settings()
    today_interval = f"{settings.REPORT_TODAY_LOOKBACK_HOURS} hours"
    period_interval = f"{settings.REPORT_PERIOD_DAYS} days"

    try:
        # --- Team stats (scoped to the supervised entities + site) ---
        team_params: list = []
        team_where = sup.agent_condition("ap", team_params)
        if effective_location:
            team_params.append(effective_location)
            team_where += f" AND ap.entity_location_id = ${len(team_params)}::uuid"
        team_row = await db.fetchrow(f"""
            SELECT
                COUNT(*) FILTER (WHERE ap.is_active = true) as total_agents,
                COUNT(*) FILTER (WHERE ap.is_active = true AND COALESCE(aw.workload_status, 'available') = 'available') as active_agents,
                COALESCE(AVG(COALESCE(aw.capacity_percentage, 0)) FILTER (WHERE ap.is_active = true), 0) as avg_capacity
            FROM agent_profiles ap
            LEFT JOIN agent_workloads aw ON aw.agent_profile_id = ap.id
            WHERE {team_where}
        """, *team_params)

        # --- Escalation stats (scoped to entity's workflow_codes + site) ---
        # Site-scoping: non-main-office supervisors only see escalations from their site's agents
        esc_site_filter = ""
        esc_params: list = []
        if wf_scope is not None:
            esc_params = [wf_scope]
            esc_base = "escalated = true AND workflow_code = ANY($1)"
            if effective_location:
                # Escalations by agents at this site (escalated_by = user_id of agent at site)
                esc_site_filter = f"AND escalated_by IN (SELECT user_id FROM agent_profiles WHERE entity_location_id = ${len(esc_params) + 1}::uuid AND is_active = true)"
                esc_params.append(effective_location)
            esc_row = await db.fetchrow(f"""
                SELECT
                    COUNT(*) as pending,
                    (SELECT COUNT(*) FROM service_request_history h
                     JOIN service_requests sr2 ON sr2.id = h.service_request_id
                     WHERE h.action = 'escalation_resolved'
                     AND h.performed_at > NOW() - INTERVAL '{today_interval}'
                     AND sr2.workflow_code = ANY($1)
                     {esc_site_filter}) as resolved_today,
                    (SELECT AVG(EXTRACT(EPOCH FROM (h2.performed_at - sr3.escalated_at)) / 3600.0)
                     FROM service_request_history h2
                     JOIN service_requests sr3 ON sr3.id = h2.service_request_id
                     WHERE h2.action = 'escalation_resolved'
                     AND h2.performed_at > NOW() - INTERVAL '{period_interval}'
                     AND sr3.workflow_code = ANY($1)
                     {esc_site_filter}) as avg_resolution_hours
                FROM service_requests
                WHERE {esc_base}
                {esc_site_filter}
            """, *esc_params)
        else:
            esc_row = await db.fetchrow(f"""
                SELECT
                    COUNT(*) as pending,
                    (SELECT COUNT(*) FROM service_request_history
                     WHERE action = 'escalation_resolved'
                     AND performed_at > NOW() - INTERVAL '{today_interval}') as resolved_today,
                    (SELECT AVG(EXTRACT(EPOCH FROM (h2.performed_at - sr3.escalated_at)) / 3600.0)
                     FROM service_request_history h2
                     JOIN service_requests sr3 ON sr3.id = h2.service_request_id
                     WHERE h2.action = 'escalation_resolved'
                     AND h2.performed_at > NOW() - INTERVAL '{period_interval}') as avg_resolution_hours
                FROM service_requests
                WHERE escalated = true
            """)

        # --- Assignment stats (scoped via service_requests join + site) ---
        if wf_scope is not None:
            asgn_site_filter = ""
            asgn_params: list = [wf_scope]
            if effective_location:
                # Only assignments to agents at this site
                asgn_site_filter = f"AND a.agent_profile_id IN (SELECT id FROM agent_profiles WHERE entity_location_id = ${len(asgn_params) + 1}::uuid AND is_active = true)"
                asgn_params.append(effective_location)
            asgn_row = await db.fetchrow(f"""
                SELECT
                    COUNT(*) FILTER (WHERE a.status = 'assigned') as pending,
                    COUNT(*) FILTER (WHERE a.status = 'in_progress') as in_progress,
                    COUNT(*) FILTER (WHERE a.status = 'completed' AND a.completed_at > NOW() - INTERVAL '{today_interval}') as completed_today
                FROM assignments a
                JOIN service_requests sr ON sr.id = a.item_id
                WHERE sr.workflow_code = ANY($1)
                {asgn_site_filter}
            """, *asgn_params)
        else:
            asgn_row = await db.fetchrow(f"""
                SELECT
                    COUNT(*) FILTER (WHERE status = 'assigned') as pending,
                    COUNT(*) FILTER (WHERE status = 'in_progress') as in_progress,
                    COUNT(*) FILTER (WHERE status = 'completed' AND completed_at > NOW() - INTERVAL '{today_interval}') as completed_today
                FROM assignments
            """)

        # --- Performance (scoped, last 30 days + site) ---
        if wf_scope is not None:
            perf_site_filter = ""
            perf_params: list = [wf_scope]
            if effective_location:
                perf_site_filter = f"AND a.agent_profile_id IN (SELECT id FROM agent_profiles WHERE entity_location_id = ${len(perf_params) + 1}::uuid AND is_active = true)"
                perf_params.append(effective_location)
            perf_row = await db.fetchrow(f"""
                SELECT
                    COALESCE(AVG(EXTRACT(EPOCH FROM (a.completed_at - a.assigned_at)) / 3600), 0) as avg_response_hours,
                    COALESCE(
                        COUNT(*) FILTER (WHERE a.completed_at IS NOT NULL AND a.completed_at < a.deadline) * 100.0
                        / NULLIF(COUNT(*) FILTER (WHERE a.completed_at IS NOT NULL), 0),
                        100.0
                    ) as sla_compliance
                FROM assignments a
                JOIN service_requests sr ON sr.id = a.item_id
                WHERE a.completed_at > NOW() - INTERVAL '{period_interval}'
                AND sr.workflow_code = ANY($1)
                {perf_site_filter}
            """, *perf_params)
        else:
            perf_row = await db.fetchrow(f"""
                SELECT
                    COALESCE(AVG(EXTRACT(EPOCH FROM (completed_at - assigned_at)) / 3600), 0) as avg_response_hours,
                    COALESCE(
                        COUNT(*) FILTER (WHERE completed_at IS NOT NULL AND completed_at < deadline) * 100.0
                        / NULLIF(COUNT(*) FILTER (WHERE completed_at IS NOT NULL), 0),
                        100.0
                    ) as sla_compliance
                FROM assignments
                WHERE completed_at > NOW() - INTERVAL '{period_interval}'
            """)

        # --- Quality score (composite: SLA + acceptance rate + response time) ---
        sla_pct = float(perf_row['sla_compliance'] or 100) / 100.0
        avg_resp_hours = float(perf_row['avg_response_hours'] or 0)
        # Acceptance rate: ratio of non-rejected to total resolved (last 30 days)
        if wf_scope is not None:
            quality_row = await db.fetchrow(f"""
                SELECT COALESCE(AVG(CASE WHEN sr.status = 'REJECTED' THEN 0.0 ELSE 1.0 END), 1.0) as acceptance_rate
                FROM service_requests sr
                JOIN assignments a ON a.item_id = sr.id
                WHERE sr.workflow_code = ANY($1)
                AND sr.updated_at >= NOW() - INTERVAL '{period_interval}'
                AND sr.status IN ('COMPLETED', 'REJECTED')
            """, wf_scope)
        else:
            quality_row = await db.fetchrow(f"""
                SELECT COALESCE(AVG(CASE WHEN status = 'REJECTED' THEN 0.0 ELSE 1.0 END), 1.0) as acceptance_rate
                FROM service_requests
                WHERE updated_at >= NOW() - INTERVAL '{period_interval}'
                AND status IN ('COMPLETED', 'REJECTED')
            """)
        acceptance_rate = float(quality_row['acceptance_rate'] or 1.0)
        # Quality score from configurable weights
        response_penalty = min(avg_resp_hours / settings.QUALITY_SCORE_MAX_RESPONSE_HOURS, 1.0) if avg_resp_hours > 0 else 0.0
        quality_score = round((
            settings.QUALITY_SCORE_SLA_WEIGHT * sla_pct
            + settings.QUALITY_SCORE_ACCEPTANCE_WEIGHT * acceptance_rate
            + settings.QUALITY_SCORE_RESPONSE_WEIGHT * (1.0 - response_penalty)
        ) * 100, 1)

        response = DashboardResponse(
            team=DashboardTeamStats(
                activeAgents=team_row['active_agents'] or 0,
                totalAgents=team_row['total_agents'] or 0,
                utilizationRate=round(float(team_row['avg_capacity'] or 0), 1),
            ),
            escalations=DashboardEscalationStats(
                pending=esc_row['pending'] or 0,
                resolvedToday=esc_row['resolved_today'] or 0,
                avgResolutionTime=round(float(esc_row['avg_resolution_hours'] or 0), 1),
            ),
            assignments=DashboardAssignmentStats(
                pending=asgn_row['pending'] or 0,
                inProgress=asgn_row['in_progress'] or 0,
                completedToday=asgn_row['completed_today'] or 0,
            ),
            performance=DashboardPerformanceStats(
                avgResponseTime=round(avg_resp_hours, 1),
                slaCompliance=round(float(perf_row['sla_compliance'] or 100), 1),
                qualityScore=quality_score,
            ),
        )

        # Cache for 30s
        try:
            await cache.set(cache_key, response.model_dump(), ttl=30)
        except Exception:
            pass  # Cache write failure is non-blocking

        logger.info(f"Dashboard loaded for supervisor {current_user.email}")
        return response

    except Exception as e:
        logger.error(f"Error loading dashboard: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to load dashboard"
        )


# ============================================================================
# ENDPOINTS - ESCALATION COUNT (LIGHTWEIGHT FOR BADGE)
# ============================================================================

@router.get("/escalations/count")
async def get_escalation_count(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("queue.view")),
):
    """Lightweight endpoint to get pending escalation count for sidebar badge.

    Escalations are decided by supervisors only: anyone else gets 0 (the
    sidebar asks for every agent context)."""
    sup = await resolve_supervision(db, current_user)
    if not sup.is_supervisor:
        return {"count": 0}
    params: list = []
    in_scope = sup.request_condition("sr", params)
    count = await db.fetchval(
        f"SELECT COUNT(*) FROM service_requests sr WHERE sr.escalated = true AND {in_scope}", *params
    )
    return {"count": count or 0}


async def _actor_agent(db, current_user) -> Optional["transitions.AgentRef"]:
    """The supervisor's own active agent profile (None for a profile-less admin)."""
    return await transitions.agent_for_user(db, UUID(str(current_user.id)))


async def _assignable_target(db, sup: Supervision, current_user,
                             agent_profile_id: Optional[UUID]) -> "transitions.AgentRef":
    """Target agent of an assignment: the given profile (in the supervisor's
    scope) or, when omitted, the supervisor themself."""
    if agent_profile_id:
        await sup.require_agent(db, agent_profile_id, as_target=True)
        try:
            return await transitions.resolve_agent(db, agent_profile_id)
        except transitions.TransitionError:
            raise TranslatedException(ErrorCode.AGENT_NOT_FOUND)
    me = await _actor_agent(db, current_user)
    if not me:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="You have no active agent profile: choose an agent")
    return me


# ============================================================================
# ENDPOINTS - AGENT MANAGEMENT
# ============================================================================

@router.get("/agents", response_model=List[AgentListItem])
async def list_agents(
    include_unavailable: bool = Query(False, description="Include unavailable agents"),
    entity_location_id: Optional[str] = Query(None, description="Filter by site location UUID (main-office supervisors only)"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view"))
):
    """
    **List all agents under supervision**

    Permissions:
    - Requires appropriate RBAC permission (see @require_permission decorator)

    Returns:
    - List of agents with workload metrics
    - Sorted by capacity (most loaded first)
    - Includes specializations and performance metrics

    Query Parameters:
    - include_unavailable: Include unavailable agents (default: false)

    Migration 048: Uses unified 'agent' role with agent_profiles for filtering
    """
    # Admin sees all; anyone else the agents of the supervised entities
    sup = await resolve_supervision(db, current_user)
    agent_ctx = sup.ctx
    entity_id = agent_ctx.get("entity_id")

    workload_repo = get_workload_repository(db)

    try:
        # Get agents - scoped by supervised entities + site
        max_capacity = 100.0 if include_unavailable else 80.0
        effective_location = _get_effective_location_id(agent_ctx, explicit_location_id=entity_location_id)
        agents_workloads = await workload_repo.get_available_agents(
            db=db,
            max_workload_pct=max_capacity,
            entity_ids=sup.entity_ids,
            entity_location_id=UUID(effective_location) if effective_location else None,
            include_unsited=not sup.location_id,
        )

        # Build response - agents_workloads is List[AgentWorkload]
        agents_list = []
        for agent in agents_workloads:
            agents_list.append(AgentListItem(
                agent_profile_id=agent.agent_profile_id,
                agent_id=agent.user_id,  # For backward compatibility
                agent_name=agent.agent_name,
                agent_email=agent.agent_email or "",
                current_assignments=agent.current_assignments,
                capacity_percentage=agent.capacity_percentage,
                workload_status=agent.workload_status,
                availability=agent.availability,
                specializations=agent.specializations,
                avg_processing_time_hours=agent.avg_processing_time_hours,
                success_rate=agent.success_rate
            ))

        logger.info(f"Agents list loaded for supervisor {current_user.email} (entity_id={entity_id})")

        return agents_list

    except Exception as e:
        logger.error(f"Error listing agents: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to list agents"
        )


@router.get("/agents/{agent_profile_id}/stats", response_model=AgentAssignmentStats)
async def get_agent_stats(
    agent_profile_id: UUID,
    period_days: int = Query(30, ge=1, le=365, description="Statistics period in days"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_performance"))
):
    """
    **Get detailed statistics for an agent**

    Permissions:
    - Requires appropriate RBAC permission (see @require_permission decorator)

    Returns:
    - Total assignments (period)
    - Completed assignments
    - Avg processing time
    - Success rate
    - Quality score avg
    - Deadline compliance rate
    - By status breakdown
    - By type breakdown

    Query Parameters:
    - period_days: Statistics period (default: 30, max: 365)

    Migration 054: Uses agent_profile_id instead of agent_id
    """
    # IDOR check: the agent must be in the supervisor's entity scope
    sup = await resolve_supervision(db, current_user)
    await sup.require_agent(db, agent_profile_id)

    assignment_repo = get_assignment_repository(db)

    try:
        stats = await assignment_repo.get_agent_stats(db, agent_profile_id, period_days)

        logger.info(
            f"Agent stats loaded for agent_profile {agent_profile_id} by supervisor {current_user.email}"
        )

        return stats

    except Exception as e:
        logger.error(f"Error getting agent stats: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to get agent statistics"
        )


@router.get("/agents/{agent_profile_id}/forecast", response_model=AgentCapacityForecast)
async def get_agent_forecast(
    agent_profile_id: UUID,
    horizon_days: int = Query(7, ge=1, le=30, description="Forecast horizon in days"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_workload"))
):
    """
    **Get capacity forecast for an agent**

    Permissions:
    - Requires appropriate RBAC permission (see @require_permission decorator)

    Returns:
    - Current capacity
    - Forecasted capacity (based on historical trends)
    - Estimated completions next period
    - Estimated new assignments
    - Can accept new assignments?
    - Max recommended new assignments

    Query Parameters:
    - horizon_days: Forecast horizon (default: 7, max: 30)

    Migration 054: Uses agent_profile_id instead of agent_id
    """
    # IDOR check: the agent must be in the supervisor's entity scope
    sup = await resolve_supervision(db, current_user)
    await sup.require_agent(db, agent_profile_id)

    workload_repo = get_workload_repository(db)

    try:
        forecast = await workload_repo.get_capacity_forecast(db, agent_profile_id, horizon_days)

        logger.info(
            f"Capacity forecast generated for agent_profile {agent_profile_id} "
            f"by supervisor {current_user.email}"
        )

        return forecast

    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(e)
        )
    except Exception as e:
        logger.error(f"Error generating forecast: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate forecast"
        )


# ============================================================================
# ENDPOINTS - WORKLOAD MANAGEMENT
# ============================================================================

@router.get("/workload/balance", response_model=WorkloadBalanceResponse)
async def get_workload_balance(
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_workload"))
):
    """
    **Get workload balance report for team**

    Permissions:
    - Requires appropriate RBAC permission (see @require_permission decorator)

    Returns:
    - Balance report (balance score, statistics)
    - List of agents with workload details
    - Recommendations for rebalancing

    Balance Score:
    - 100 = Perfect balance (all agents have same workload)
    - 70-99 = Good balance
    - 50-69 = Moderate imbalance
    - <50 = High imbalance (rebalancing recommended)

    Recommendations:
    - Auto-generated based on balance score
    - Suggests specific reassignments

    Migration 048: Uses unified 'agent' role with agent_profiles for filtering
    """
    # Admin sees all; anyone else the agents of the supervised entities
    sup = await resolve_supervision(db, current_user)
    agent_ctx = sup.ctx
    entity_id = agent_ctx.get("entity_id")
    effective_location = _get_effective_location_id(agent_ctx)
    workload_repo = get_workload_repository(db)

    try:
        # Get balance report - scoped by supervised entities
        report = await workload_repo.get_workload_balance_report(
            db=db,
            entity_ids=sup.entity_ids,
            location_id=sup.location_id,
        )

        # Get agent list - scoped by supervised entities + site
        agents_workloads = await workload_repo.get_available_agents(
            db=db,
            max_workload_pct=100.0,
            entity_ids=sup.entity_ids,
            entity_location_id=UUID(effective_location) if effective_location else None,
            include_unsited=not sup.location_id,
        )

        # Build response - agents_workloads is List[AgentWorkload]
        agents_list = []
        for agent in agents_workloads:
            agents_list.append(AgentListItem(
                agent_profile_id=agent.agent_profile_id,
                agent_id=agent.user_id,  # For backward compatibility
                agent_name=agent.agent_name,
                agent_email=agent.agent_email or "",
                current_assignments=agent.current_assignments,
                capacity_percentage=agent.capacity_percentage,
                workload_status=agent.workload_status,
                availability=agent.availability,
                specializations=agent.specializations,
                avg_processing_time_hours=agent.avg_processing_time_hours,
                success_rate=agent.success_rate
            ))

        # Generate recommendations
        recommendations = []

        if report.rebalancing_needed:
            recommendations.append({
                "type": "rebalance",
                "priority": "high",
                "message": f"Workload imbalance detected (balance score: {report.balance_score:.0f}/100)"
            })

        if report.overloaded_agents > 0:
            recommendations.append({
                "type": "overload",
                "priority": "urgent",
                "message": f"{report.overloaded_agents} agent(s) overloaded - consider reassignment"
            })

        if report.balance_score < 50:
            recommendations.append({
                "type": "urgent_rebalance",
                "priority": "urgent",
                "message": "Critical workload imbalance - immediate action recommended"
            })

        response = WorkloadBalanceResponse(
            report=report,
            agents=agents_list,
            recommendations=recommendations
        )

        logger.info(
            f"Workload balance report generated for entity_id={entity_id} "
            f"by supervisor {current_user.email}"
        )

        return response

    except Exception as e:
        logger.error(f"Error generating balance report: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate balance report"
        )


# ============================================================================
# ENDPOINTS - ASSIGNMENT RULES MANAGEMENT
# ============================================================================

# Rules scope (P8-3b). A rule belongs to one entity (entity_id = entities.code)
# or is global (entity_id NULL, admin only). Readable within the supervision
# scope (plus the global rules, which apply to it); writable by a supervisor of
# that entity — a site supervisor only for rules pinned to their site, since an
# entity rule steers the dispatch of every site. Out of scope answers 404 so
# rule ids cannot be probed. Before: no check on get/update/activate/archive,
# and create compared the client's entity_type to the agent type (403 turned
# into a 500 by a blanket except).

_GLOBAL_RULE_TYPE = "global"


def _rule_site(conditions: Optional[Dict[str, Any]]) -> Optional[str]:
    site = (conditions or {}).get("entity_location_id")
    return None if site in (None, "") else str(site)


def _rule_entity_codes(sup: Supervision) -> Optional[List[str]]:
    """Entities whose rules the caller sees (global rules come on top); None = all."""
    return None if sup.is_admin else sorted(sup.scope.entity_codes)


async def _rule_owner(db, sup: Supervision, entity_code: Optional[str]):
    """(entity_id, entity_type) stored for a rule of ``entity_code``: an
    entity of the caller's scope, its type read from entities (never client
    input). No entity = global rule, admin only."""
    if not entity_code:
        if not sup.is_admin:
            raise TranslatedException(ErrorCode.RULE_ENTITY_FORBIDDEN)
        return None, _GLOBAL_RULE_TYPE
    row = await db.fetchrow("SELECT code, entity_type FROM entities WHERE code = $1", entity_code)
    if not row:
        raise TranslatedException(ErrorCode.RULE_ENTITY_UNKNOWN)
    if not sup.scope.allows_entity(row["code"]):
        raise TranslatedException(ErrorCode.RULE_ENTITY_FORBIDDEN)
    return row["code"], row["entity_type"]


async def _rule_conditions(db, sup: Supervision, entity_code: Optional[str],
                           conditions: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Conditions as stored: a site supervisor's rule is pinned to their site;
    a site named in the conditions must be a site of the rule's entity."""
    conditions = dict(conditions or {})
    site = _rule_site(conditions)
    if sup.location_id:
        if site is None:
            site = conditions["entity_location_id"] = sup.location_id
        elif site != sup.location_id:
            raise TranslatedException(ErrorCode.RULE_SITE_ONLY)
    if site is not None:
        try:
            site = str(UUID(site))
        except ValueError:
            raise TranslatedException(ErrorCode.RULE_SITE_INVALID)
        exists = await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM entity_locations WHERE id = $1::uuid"
            " AND ($2::text IS NULL OR entity_code = $2::text))",
            site, entity_code,
        )
        if not exists:
            raise TranslatedException(ErrorCode.RULE_SITE_INVALID)
        conditions["entity_location_id"] = site
    return conditions


async def _require_rule(db, sup: Supervision, rule_id: UUID, *, write: bool = False) -> AssignmentRule:
    rule = await get_rules_repository(db).get_by_id(db, rule_id)
    if not rule or not (sup.is_admin or rule.entity_id is None or sup.scope.allows_entity(rule.entity_id)):
        raise TranslatedException(ErrorCode.RULE_NOT_FOUND)
    if write:
        sup.require_supervisor()
        if rule.entity_id is None and not sup.is_admin:
            raise TranslatedException(ErrorCode.RULE_ENTITY_FORBIDDEN)
        if sup.location_id and _rule_site(rule.conditions) != sup.location_id:
            raise TranslatedException(ErrorCode.RULE_SITE_ONLY)
    return rule


@router.post("/rules", response_model=AssignmentRule, status_code=status.HTTP_201_CREATED)
async def create_rule(
    rule_data: AssignmentRuleCreate,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("rules.create"))
):
    """
    **Create an assignment rule**

    - entity_id: CODE of an entity the caller supervises (entities.code);
      null = global rule, admin only. entity_type is derived from the entity.
    - conditions: item_types (workflow codes), min/max_amount, min_priority,
      entity_location_id (a site of the entity); empty = every file of the entity.
      A site supervisor's rule is pinned to their site.
    - actions: selection_strategy, specializations, max_workload_pct (at least one).

    The rule applies to the files of its entity only (and a global rule to all).
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    entity_id, entity_type = await _rule_owner(db, sup, rule_data.entity_id)
    conditions = await _rule_conditions(db, sup, entity_id, rule_data.conditions)
    data = rule_data.model_copy(
        update={"entity_id": entity_id, "entity_type": entity_type, "conditions": conditions}
    )
    rule = await get_rules_repository(db).create(db, data, created_by=UUID(current_user.id))
    logger.info(f"Assignment rule {rule.id} created for {entity_id or 'all entities'} by {current_user.id}")
    return rule


@router.get("/rules", response_model=PaginatedRulesResponse)
async def list_rules(
    status_filter: Optional[RuleStatus] = Query(None, description="Filter by status"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("rules.view"))
):
    """
    **List assignment rules (paginated, priority DESC)**

    The rules of the entities the caller supervises plus the global rules
    (every rule for an admin; only the global ones without an agent profile).
    """
    sup = await resolve_supervision(db, current_user)
    entity_codes = _rule_entity_codes(sup)
    rules_repo = get_rules_repository(db)
    rules = await rules_repo.get_all(
        db=db, entity_codes=entity_codes, status=status_filter,
        order_by_priority=True, limit=page_size, offset=(page - 1) * page_size,
    )
    total = await rules_repo.count(db=db, entity_codes=entity_codes, status=status_filter)
    return PaginatedRulesResponse(items=rules, total=total, page=page, page_size=page_size)


@router.get("/rules/{rule_id}", response_model=AssignmentRule)
async def get_rule(
    rule_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("rules.view"))
):
    """**Get an assignment rule** (404 outside the caller's scope)"""
    sup = await resolve_supervision(db, current_user)
    return await _require_rule(db, sup, rule_id)


@router.put("/rules/{rule_id}", response_model=AssignmentRule)
async def update_rule(
    rule_id: UUID,
    update_data: AssignmentRuleUpdate,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("rules.edit"))
):
    """**Update an assignment rule** — same entity/site rules as creation; an
    archived rule is frozen and archiving goes through DELETE (409)."""
    sup = await resolve_supervision(db, current_user)
    rule = await _require_rule(db, sup, rule_id, write=True)
    if rule.status == RuleStatus.ARCHIVED or update_data.status == RuleStatus.ARCHIVED:
        raise TranslatedException(ErrorCode.RULE_STATUS_CONFLICT)
    entity_id, entity_type = await _rule_owner(db, sup, update_data.entity_id or rule.entity_id)
    conditions = await _rule_conditions(
        db, sup, entity_id, update_data.conditions if update_data.conditions is not None else rule.conditions
    )
    data = update_data.model_copy(
        update={"entity_id": entity_id, "entity_type": entity_type, "conditions": conditions}
    )
    updated = await get_rules_repository(db).update(db, rule_id, data, updated_by=UUID(current_user.id))
    if not updated:  # archived in between
        raise TranslatedException(ErrorCode.RULE_STATUS_CONFLICT)
    logger.info(f"Rule {rule_id} updated by {current_user.id}")
    return updated


@router.post("/rules/{rule_id}/activate", response_model=AssignmentRule)
async def activate_rule(
    rule_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("rules.activate"))
):
    """**Activate a rule (draft/inactive → active)**; 409 from another status."""
    sup = await resolve_supervision(db, current_user)
    await _require_rule(db, sup, rule_id, write=True)
    activated = await get_rules_repository(db).activate(db, rule_id)
    if not activated:
        raise TranslatedException(ErrorCode.RULE_STATUS_CONFLICT)
    logger.info(f"Rule {rule_id} activated by {current_user.id}")
    return activated


@router.post("/rules/{rule_id}/deactivate", response_model=AssignmentRule)
async def deactivate_rule(
    rule_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("rules.activate"))
):
    """**Deactivate a rule (active → inactive)**; 409 when not active."""
    sup = await resolve_supervision(db, current_user)
    await _require_rule(db, sup, rule_id, write=True)
    deactivated = await get_rules_repository(db).deactivate(db, rule_id)
    if not deactivated:
        raise TranslatedException(ErrorCode.RULE_STATUS_CONFLICT)
    logger.info(f"Rule {rule_id} deactivated by {current_user.id}")
    return deactivated


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
async def archive_rule(
    rule_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("rules.delete"))
):
    """**Archive a rule (soft delete)**"""
    sup = await resolve_supervision(db, current_user)
    await _require_rule(db, sup, rule_id, write=True)
    await get_rules_repository(db).archive(db, rule_id, updated_by=UUID(current_user.id))
    logger.info(f"Rule {rule_id} archived by {current_user.id}")
    return None


# ============================================================================
# ENDPOINTS - ESCALATIONS MANAGEMENT
# ============================================================================

class EscalationListItem(BaseModel):
    """Escalation item for supervisor list"""
    id: UUID
    queue_id: UUID
    reason: str
    priority_score: float
    priority: str = "NORMAL"
    status: str
    escalation_status: str
    case_reference: str
    case_type: str
    escalated_by_id: Optional[UUID] = None
    escalated_by_name: str
    escalated_by_email: str
    escalated_at: datetime
    created_at: datetime
    assigned_to_name: Optional[str] = None
    location_id: Optional[UUID] = None
    location_name: Optional[str] = None
    # SLA (escalation_sla_service thresholds): ok < 4h <= warning < 24h <= overdue; expires (back to dispatch) at 72h
    age_hours: float = 0.0
    sla_state: Literal["ok", "warning", "overdue"] = "ok"
    expires_at: Optional[datetime] = None
    # Four-eyes (P8-3): the caller escalated it, so another supervisor decides
    escalated_by_me: bool = False


class EscalationPage(BaseModel):
    items: List[EscalationListItem]
    total: int
    page: int
    page_size: int


class EscalationFacet(BaseModel):
    value: str
    label: str
    count: int


class EscalationFacets(BaseModel):
    """Filter options of the caller's escalations, with counts."""
    workflows: List[EscalationFacet]
    sites: List[EscalationFacet]
    escalators: List[EscalationFacet]
    sla: Dict[str, int]
    priorities: Dict[str, int]


class EscalationStatsResponse(BaseModel):
    """Escalation statistics"""
    pending: int
    in_review: int
    resolved_today: int
    total: int


EscalationStatus = Literal["pending", "in_review", "resolved"]
SlaState = Literal["ok", "warning", "overdue"]
EscalationPriority = Literal["URGENT", "HIGH", "NORMAL", "LOW"]

# age-based SLA state of an escalation (same thresholds as the SLA job)
_SLA_STATE_SQL = f"""CASE
    WHEN sr.escalated_at < NOW() - INTERVAL '{ESCALATION_SLA_ESCALATION_HOURS} hours' THEN 'overdue'
    WHEN sr.escalated_at < NOW() - INTERVAL '{ESCALATION_SLA_WARNING_HOURS} hours' THEN 'warning'
    ELSE 'ok' END"""


def _escalation_conditions(sup, status_filter, params: list, *, workflow_code=None, location_id=None,
                           escalated_by=None, priority=None, min_age_hours=None, sla_state=None,
                           search=None) -> List[str]:
    """WHERE conditions of the escalation list/facets, parameters appended."""
    settings = get_settings()
    conditions = ["sr.escalated = true"]
    # Status filter (pending = no assignee, in_review = has assignee)
    if status_filter == "pending":
        conditions.append("sr.assigned_to IS NULL")
    elif status_filter == "in_review":
        conditions.append("sr.assigned_to IS NOT NULL")
    elif status_filter == "resolved":
        # Resolved = no longer escalated but was resolved recently
        conditions[0] = "sr.escalated = false"
        conditions.append(f"""EXISTS (
            SELECT 1 FROM service_request_history h
            WHERE h.service_request_id = sr.id
            AND h.action = 'escalation_resolved'
            AND h.performed_at > NOW() - INTERVAL '{int(settings.REPORT_ESCALATION_RECENT_DAYS)} days'
        )""")
    # Scope: requests of the supervised entities (fail closed when empty)
    conditions.append(sup.request_condition("sr", params))
    if workflow_code:
        params.append(workflow_code)
        conditions.append(f"sr.workflow_code = ${len(params)}")
    if location_id:
        params.append(location_id)
        conditions.append(f"sr.entity_location_id = ${len(params)}::uuid")
    if escalated_by:
        params.append(escalated_by)
        conditions.append(f"sr.escalated_by = ${len(params)}::uuid")
    if priority:
        params.append(priority)
        conditions.append(f"sr.priority::text = ${len(params)}")
    if min_age_hours:
        params.append(min_age_hours)
        conditions.append(f"sr.escalated_at < NOW() - make_interval(hours => ${len(params)}::int)")
    if sla_state and status_filter != "resolved":
        params.append(sla_state)
        conditions.append(f"({_SLA_STATE_SQL}) = ${len(params)}")
    if search:
        params.append(f"%{search.strip()}%")
        n = len(params)
        conditions.append(f"(sr.reference ILIKE ${n} OR sr.escalation_reason ILIKE ${n}"
                          f" OR concat_ws(' ', escalator.first_name, escalator.last_name) ILIKE ${n})")
    return conditions


@router.get("/escalations", response_model=EscalationPage)
async def list_escalations(
    status_filter: Optional[EscalationStatus] = Query(None, description="pending, in_review or resolved"),
    include_resolved: bool = Query(False, description="Include resolved escalations"),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    workflow_code: Optional[str] = Query(None, max_length=100),
    location_id: Optional[UUID] = Query(None, description="Site of the request"),
    escalated_by: Optional[UUID] = Query(None, description="User who escalated"),
    priority: Optional[EscalationPriority] = Query(None),
    min_age_hours: Optional[int] = Query(None, ge=1, le=24 * 30),
    sla_state: Optional[SlaState] = Query(None),
    search: Optional[str] = Query(None, max_length=100, description="Reference, reason or escalating agent"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("queue.view"))
):
    """
    **Escalated service requests of the supervisor's scope, paginated and
    filtered server-side** (oldest SLA first is the caller's choice through
    ``sla_state``; the list is newest first). ``total`` counts every match.
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()

    params: list = []
    conditions = _escalation_conditions(
        sup, status_filter, params, workflow_code=workflow_code, location_id=location_id,
        escalated_by=escalated_by, priority=priority, min_age_hours=min_age_hours,
        sla_state=sla_state, search=search)
    where_clause = " AND ".join(conditions)
    params.extend([page_size, (page - 1) * page_size])
    n = len(params)

    rows = await db.fetch(f"""
        SELECT
            sr.id,
            sr.reference,
            sr.workflow_code,
            sr.status,
            sr.priority,
            sr.escalation_reason,
            sr.escalated_at,
            sr.escalated_by,
            sr.assigned_to,
            sr.created_at,
            sr.entity_location_id,
            el.location_name,
            escalator.first_name as esc_first, escalator.last_name as esc_last,
            escalator.email as esc_email,
            assignee.first_name as asgn_first, assignee.last_name as asgn_last,
            CASE
                WHEN sr.escalated = false THEN 'resolved'
                WHEN sr.assigned_to IS NOT NULL THEN 'in_review'
                ELSE 'pending'
            END as escalation_status,
            {_SLA_STATE_SQL} as sla_state,
            EXTRACT(EPOCH FROM (NOW() - sr.escalated_at)) / 3600.0 as age_hours,
            COUNT(*) OVER () as total_count
        FROM service_requests sr
        LEFT JOIN users escalator ON escalator.id = sr.escalated_by
        LEFT JOIN users assignee ON assignee.id = sr.assigned_to
        LEFT JOIN entity_locations el ON el.id = sr.entity_location_id
        WHERE {where_clause}
        ORDER BY sr.escalated_at DESC NULLS LAST
        LIMIT ${n - 1} OFFSET ${n}
    """, *params)

    # Map priority enum to numeric score for frontend badge colors
    PRIORITY_SCORES = {'URGENT': 90.0, 'HIGH': 70.0, 'NORMAL': 40.0, 'LOW': 10.0}
    total = rows[0]['total_count'] if rows else 0
    if not rows and page > 1:  # past the last page: still report the total
        count_params: list = []
        total = await db.fetchval(
            "SELECT count(*) FROM service_requests sr LEFT JOIN users escalator ON escalator.id = sr.escalated_by"
            " WHERE " + " AND ".join(_escalation_conditions(
                sup, status_filter, count_params, workflow_code=workflow_code, location_id=location_id,
                escalated_by=escalated_by, priority=priority, min_age_hours=min_age_hours,
                sla_state=sla_state, search=search)),
            *count_params) or 0

    items = []
    for row in rows:
        escalated_at = row['escalated_at'] or row['created_at']
        resolved = row['escalation_status'] == 'resolved'
        items.append(EscalationListItem(
            id=row['id'],
            queue_id=row['id'],  # Frontend uses queue_id for mutations — map to sr.id
            reason=row['escalation_reason'] or '',
            priority_score=PRIORITY_SCORES.get(str(row['priority']), 40.0),
            priority=str(row['priority'] or 'NORMAL'),
            status=row['status'],
            escalation_status=row['escalation_status'],
            case_reference=row['reference'] or '',
            case_type=row['workflow_code'] or '',
            escalated_by_id=row['escalated_by'],
            escalated_by_name=f"{row['esc_first'] or ''} {row['esc_last'] or ''}".strip() or 'Unknown',
            escalated_by_email=row['esc_email'] or '',
            escalated_at=escalated_at,
            created_at=row['created_at'],
            assigned_to_name=(f"{row['asgn_first'] or ''} {row['asgn_last'] or ''}".strip() or None) if row['assigned_to'] else None,
            location_id=row['entity_location_id'],
            location_name=row['location_name'],
            age_hours=round(float(row['age_hours'] or 0), 1),
            sla_state='ok' if resolved else row['sla_state'],
            expires_at=None if resolved or not row['escalated_at']
            else row['escalated_at'] + timedelta(hours=ESCALATION_SLA_EXPIRATION_HOURS),
            escalated_by_me=row['escalated_by'] is not None and str(row['escalated_by']) == str(current_user.id),
        ))
    return EscalationPage(items=items, total=int(total), page=page, page_size=page_size)


@router.get("/escalations/facets", response_model=EscalationFacets)
async def get_escalation_facets(
    status_filter: Optional[EscalationStatus] = Query("pending"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("queue.view"))
):
    """Filter options (workflows, sites, escalating agents) of the escalations
    the caller supervises, with counts, plus the SLA and priority breakdown:
    the filters only offer values that return something."""
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    params: list = []
    where = " AND ".join(_escalation_conditions(sup, status_filter, params))
    rows = await db.fetch(f"""
        SELECT sr.workflow_code, COALESCE(w.name_es, sr.workflow_code) AS workflow_name,
               sr.entity_location_id, el.location_name,
               sr.escalated_by, concat_ws(' ', escalator.first_name, escalator.last_name) AS escalator_name,
               sr.priority::text AS priority, {_SLA_STATE_SQL} AS sla_state, count(*) AS n
        FROM service_requests sr
        LEFT JOIN users escalator ON escalator.id = sr.escalated_by
        LEFT JOIN entity_locations el ON el.id = sr.entity_location_id
        LEFT JOIN workflows w ON w.code = sr.workflow_code
        WHERE {where}
        GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
    """, *params)

    def facet(key, label_key):
        acc: Dict[str, list] = {}
        for r in rows:
            if r[key] is None:
                continue
            k = str(r[key])
            entry = acc.setdefault(k, [r[label_key] or k, 0])
            entry[1] += r["n"]
        return sorted((EscalationFacet(value=k, label=v[0], count=v[1]) for k, v in acc.items()),
                      key=lambda f: (-f.count, f.label))

    sla = {"ok": 0, "warning": 0, "overdue": 0}
    priorities: Dict[str, int] = {}
    for r in rows:
        if status_filter != "resolved":
            sla[r["sla_state"]] += r["n"]
        priorities[r["priority"] or "NORMAL"] = priorities.get(r["priority"] or "NORMAL", 0) + r["n"]
    return EscalationFacets(
        workflows=facet("workflow_code", "workflow_name"),
        sites=facet("entity_location_id", "location_name"),
        escalators=facet("escalated_by", "escalator_name"),
        sla=sla, priorities=priorities,
    )


@router.get("/escalations/stats", response_model=EscalationStatsResponse)
async def get_escalation_stats(
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("queue.view"))
):
    """
    **Get escalation statistics from service_requests**

    Returns counts of escalations by status.
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    settings = get_settings()
    today_interval = f"{settings.REPORT_TODAY_LOOKBACK_HOURS} hours"

    params: list = []
    in_scope = sup.request_condition("sr", params)
    in_scope_resolved = in_scope.replace("sr.", "sr2.")
    row = await db.fetchrow(f"""
        SELECT
            COUNT(*) FILTER (WHERE sr.assigned_to IS NULL) as pending,
            COUNT(*) FILTER (WHERE sr.assigned_to IS NOT NULL) as in_review,
            (SELECT COUNT(*) FROM service_request_history h
             JOIN service_requests sr2 ON sr2.id = h.service_request_id
             WHERE h.action = 'escalation_resolved'
             AND h.performed_at > NOW() - INTERVAL '{today_interval}'
             AND {in_scope_resolved}) as resolved_today,
            COUNT(*) as total
        FROM service_requests sr
        WHERE sr.escalated = true AND {in_scope}
    """, *params)

    return EscalationStatsResponse(
        pending=row['pending'] or 0,
        in_review=row['in_review'] or 0,
        resolved_today=row['resolved_today'] or 0,
        total=row['total'] or 0
    )


@router.post("/escalations/{queue_id}/assign")
async def assign_escalation(
    queue_id: UUID,
    agent_id: Optional[UUID] = None,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("queue.assign"))
):
    """
    **Assign an escalated service request to an agent (or self)**

    queue_id is actually the service_request.id (frontend compatibility).
    agent_id is an agent_profile_id; omitted = the supervisor takes it.
    """
    # Supervisor of the request's entity; the target must be able to open it
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    await sup.require_request(db, queue_id)

    target = await _assignable_target(db, sup, current_user, agent_id)
    await require_target_handles(db, target, queue_id)
    actor = await _actor_agent(db, current_user)
    try:
        await transitions.assign(
            db, queue_id, target=target,
            actor_user_id=UUID(str(current_user.id)),
            actor_profile_id=actor.profile_id if actor else None,
            escalated=True,
            history_action="escalation_assigned",
            comment="escalation_assigned",
        )
    except transitions.TransitionError as exc:
        raise transitions.http_error(exc)

    logger.info(f"Escalation {queue_id} assigned to {target.user_id} by {current_user.email}")
    return {"message": "Escalation assigned", "queue_id": str(queue_id), "assigned_to": str(target.user_id)}


class ResolveEscalationRequest(BaseModel):
    """Request to resolve an escalation"""
    resolution_notes: str = Field(..., min_length=5, max_length=500)


@router.post("/escalations/{queue_id}/resolve")
async def resolve_escalation(
    queue_id: UUID,
    request_data: ResolveEscalationRequest,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("queue.complete"))
):
    """
    **Resolve an escalation on a service request**

    queue_id is actually service_request.id (frontend compatibility).
    Hands the request back to the agent who escalated it, with the
    resolution notes in history (409 if that agent is no longer active).
    """
    # Supervisors of the request's entity only (four-eyes checked under the lock)
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    await sup.require_request(db, queue_id)

    actor = await _actor_agent(db, current_user)
    try:
        target = await transitions.return_to_escalator(
            db, queue_id,
            actor_user_id=UUID(str(current_user.id)),
            actor_profile_id=actor.profile_id if actor else None,
            notes=request_data.resolution_notes,
        )
    except transitions.TransitionError as exc:
        raise transitions.http_error(exc)

    logger.info(f"Escalation {queue_id} resolved by {current_user.email}: {request_data.resolution_notes}")
    return {"message": "Escalation resolved", "queue_id": str(queue_id), "assigned_to": str(target.user_id)}


# ============================================================================
# SUPERVISOR DIRECT ACTIONS (approve / reject bypassing agent)
# ============================================================================

class SupervisorApproveRequest(BaseModel):
    """Supervisor approves an escalated request directly"""
    notes: Optional[str] = Field(None, max_length=500)


class SupervisorRejectRequest(BaseModel):
    """Supervisor rejects an escalated request directly"""
    rejection_reason: str = Field(..., min_length=5, max_length=500)


async def _supervisor_decide(
    db, request_id: UUID, current_user: UserResponse, background_tasks: BackgroundTasks, *,
    decision: str, notes: Optional[str] = None, rejection_reason: Optional[str] = None,
) -> str:
    """Approve/reject an escalated request through the transition service and
    schedule the same post-commit effects as an agent decision (appointment,
    certificate PDF, citizen notification, batch completion)."""
    result = await transitions.decide(
        db, request_id,
        actor_user_id=UUID(str(current_user.id)),
        decision=decision,
        as_supervisor=True,
        comment=notes,
        rejection_reason=rejection_reason,
    )
    effects = DecisionEffects.from_result(result, actor=current_user)
    if decision == "approve":
        new_status, appointment_info = await effects.after_approve(db)
        effects.schedule_approve(background_tasks, appointment_info)
        return new_status
    effects.schedule_reject(background_tasks, rejection_reason)
    return result.new_status


@router.post("/escalations/{queue_id}/approve")
async def supervisor_approve(
    queue_id: UUID,
    request_data: SupervisorApproveRequest,
    background_tasks: BackgroundTasks,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("queue.complete"))
):
    """
    **Supervisor approves an escalated service request directly**

    Same outcome as an agent approval (COMPLETED when paid and no appointment
    is pending, else DOSSIER_VALIDE), escalation cleared, queue and
    assignment closed, citizen notified with the validation certificate.
    """
    # Supervisors of the request's entity only (four-eyes checked under the lock)
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    await sup.require_request(db, queue_id)

    try:
        new_status = await _supervisor_decide(db, queue_id, current_user, background_tasks,
                                              decision="approve", notes=request_data.notes)
    except transitions.TransitionError as exc:
        raise transitions.http_error(exc)

    logger.info(f"Supervisor {current_user.email} approved escalation {queue_id} directly")
    return {
        "message": "Service request approved by supervisor",
        "queue_id": str(queue_id),
        "new_status": new_status
    }


@router.post("/escalations/{queue_id}/reject")
async def supervisor_reject(
    queue_id: UUID,
    request_data: SupervisorRejectRequest,
    background_tasks: BackgroundTasks,
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("queue.complete"))
):
    """
    **Supervisor rejects an escalated service request directly**

    status → REJECTED, escalation cleared, queue and assignment closed,
    citizen notified.
    """
    # Supervisors of the request's entity only (four-eyes checked under the lock)
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    await sup.require_request(db, queue_id)

    try:
        new_status = await _supervisor_decide(db, queue_id, current_user, background_tasks,
                                              decision="reject",
                                              rejection_reason=request_data.rejection_reason)
    except transitions.TransitionError as exc:
        raise transitions.http_error(exc)

    logger.info(f"Supervisor {current_user.email} rejected escalation {queue_id}: {request_data.rejection_reason}")
    return {
        "message": "Service request rejected by supervisor",
        "queue_id": str(queue_id),
        "new_status": new_status
    }


# ============================================================================
# BULK ESCALATION ACTIONS
# ============================================================================

class BulkEscalationAction(BaseModel):
    """Request body for bulk escalation operations"""
    request_ids: List[UUID] = Field(..., min_length=1, max_length=50)
    action: Literal['resolve', 'assign', 'approve', 'reject']
    resolution_notes: Optional[str] = Field(None, max_length=500)
    agent_id: Optional[UUID] = None
    notes: Optional[str] = Field(None, max_length=500)
    rejection_reason: Optional[str] = Field(None, max_length=500)


@router.post("/escalations/bulk-action")
async def bulk_escalation_action(
    body: BulkEscalationAction,
    background_tasks: BackgroundTasks,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("queue.complete"))
):
    """
    **Bulk action on multiple escalated service requests**

    Supports: resolve, assign, approve, reject.
    All request_ids must be escalated and within the supervisor's entity scope.
    Returns processed count and any individual failures.
    """
    logger = logging.getLogger(__name__)

    # Validate conditional required fields
    if body.action == 'resolve' and (not body.resolution_notes or len(body.resolution_notes.strip()) < 5):
        raise HTTPException(status_code=422, detail="resolution_notes required (min 5 chars) for resolve action")
    if body.action == 'assign' and not body.agent_id:
        raise HTTPException(status_code=422, detail="agent_id required for assign action")
    if body.action == 'reject' and (not body.rejection_reason or len(body.rejection_reason.strip()) < 5):
        raise HTTPException(status_code=422, detail="rejection_reason required (min 5 chars) for reject action")

    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()

    # Verify all IDs are escalated and in the supervisor's scope
    params: list = [body.request_ids]
    in_scope = sup.request_condition("sr", params)
    valid_rows = await db.fetch(f"""
        SELECT sr.id, sr.reference, sr.status
        FROM service_requests sr
        WHERE sr.id = ANY($1::uuid[])
          AND sr.escalated = true
          AND {in_scope}
    """, *params)

    valid_ids = {row['id'] for row in valid_rows}
    failed = [str(rid) for rid in body.request_ids if rid not in valid_ids]

    if not valid_ids:
        raise HTTPException(status_code=404, detail="No valid escalated requests found in scope")

    # One transition (own transaction + row lock) per request: a request that
    # changed meanwhile fails alone instead of being overwritten.
    actor = await _actor_agent(db, current_user)
    actor_id = UUID(str(current_user.id))
    target = None
    if body.action == 'assign':
        target = await _assignable_target(db, sup, current_user, body.agent_id)

    processed = 0
    for rid in body.request_ids:
        if rid not in valid_ids:
            continue
        try:
            if body.action == 'resolve':
                await transitions.return_to_escalator(
                    db, rid, actor_user_id=actor_id,
                    actor_profile_id=actor.profile_id if actor else None,
                    notes=body.resolution_notes,
                )
            elif body.action == 'assign':
                if not await target_handles_request(db, target, rid):
                    logger.info(f"Bulk escalation assign skipped {rid}: target outside the request's entity")
                    failed.append(str(rid))
                    continue
                await transitions.assign(
                    db, rid, target=target, actor_user_id=actor_id,
                    actor_profile_id=actor.profile_id if actor else None,
                    escalated=True, history_action="escalation_assigned",
                    comment="bulk_escalation_assigned",
                )
            else:
                await _supervisor_decide(
                    db, rid, current_user, background_tasks, decision=body.action,
                    notes=body.notes, rejection_reason=body.rejection_reason,
                )
            processed += 1
        except transitions.TransitionError as exc:
            logger.info(f"Bulk escalation {body.action} skipped {rid}: {exc.detail}")
            failed.append(str(rid))

    logger.info(f"Bulk escalation {body.action}: {processed} processed, {len(failed)} failed by {current_user.email}")

    return {
        "message": f"Bulk {body.action} completed",
        "processed": processed,
        "failed": failed,
        "total_requested": len(body.request_ids)
    }


@router.get("/rules/effectiveness/report", response_model=List[RuleEffectivenessItem])
async def get_rules_effectiveness(
    min_applications: int = Query(10, ge=1, description="Minimum applications to include"),
    current_user: UserResponse = Depends(get_current_user),
    db = Depends(get_db_connection),
    _: None = Depends(permission_required("rules.view_effectiveness"))
):
    """
    **Get rule effectiveness report**

    Permissions:
    - Requires: rules.view_effectiveness

    Returns:
    - Rules with effectiveness metrics
    - Sorted by effectiveness score (DESC)
    - Filters rules with minimum applications

    Metrics:
    - times_matched: How many times conditions matched
    - times_applied: How many times actions were applied
    - success_rate: Percentage of successful assignments
    - effectiveness_score: success_rate * 100
    - application_rate: (applied / matched) * 100

    Query Parameters:
    - min_applications: Minimum times_applied (default: 10)

    Returns the active rules of the caller's entities plus the global ones
    (every rule for an admin), sorted by effectiveness score.
    """
    sup = await resolve_supervision(db, current_user)
    report_data = await get_rules_repository(db).get_effectiveness_report(
        entity_codes=_rule_entity_codes(sup), min_times_applied=min_applications
    )
    return [
        RuleEffectivenessItem(
            rule_id=row["id"],
            rule_name=row["name"],
            priority=row["priority"],
            times_applied=row["times_applied"],
            times_matched=row["times_matched"],
            success_rate=float(row["success_rate"]),
            effectiveness_score=float(row["effectiveness_score"]),
            application_rate=float(row["application_rate"]),
            last_applied_at=row.get("last_applied_at")
        )
        for row in report_data
    ]


# ============================================================================
# ENDPOINTS - WORKLOAD REBALANCE
# ============================================================================

class RebalanceDetail(BaseModel):
    from_agent_name: str
    to_agent_name: str
    request_id: str
    workflow_code: str

class RebalanceResult(BaseModel):
    reassignments_made: int
    details: List[RebalanceDetail]
    message: str


@router.post("/workload/rebalance", response_model=RebalanceResult)
async def rebalance_workload(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("agent.manage_workload"))
):
    """
    Automatically rebalance workload by moving assignments from
    overloaded agents to underloaded agents of the supervised entities. A
    request only moves to an agent whose own scope covers it.
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    actor = await _actor_agent(db, current_user)
    result = await rebalance_entity_workload(
        None, db, UUID(str(current_user.id)),
        agent_condition=sup.agent_condition,
        actor_profile_id=actor.profile_id if actor else None,
        method="manual",  # supervisor-initiated
    )
    if result.get("busy"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="A workload rebalance is already running, retry in a moment")
    logger.info(f"Workload rebalanced: {result['reassignments_made']} reassignments by supervisor {current_user.email}")
    return RebalanceResult(
        reassignments_made=result["reassignments_made"],
        details=[RebalanceDetail(from_agent_name=d["from_agent"], to_agent_name=d["to_agent"],
                                 request_id=d["request_id"], workflow_code=d["workflow_code"])
                 for d in result["details"]],
        message=result["message"],
    )



# ============================================================================
# ENDPOINTS - AGENT TRENDS
# ============================================================================

class AgentTrendPoint(BaseModel):
    period: str  # "2026-02-01" or "2026-W07"
    processed: int = 0
    approved: int = 0
    rejected: int = 0
    avg_processing_hours: float = 0.0
    sla_compliance_pct: float = 0.0

class AgentTrendsResponse(BaseModel):
    agent_id: str
    agent_name: str
    period_days: int
    granularity: str  # "daily" | "weekly" | "monthly"
    data_points: List[AgentTrendPoint]


@router.get("/agents/{agent_profile_id}/trends", response_model=AgentTrendsResponse)
async def get_agent_trends(
    agent_profile_id: UUID,
    period_days: int = Query(30, ge=7, le=365),
    granularity: str = Query("weekly", pattern="^(daily|weekly|monthly)$"),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_performance"))
):
    """
    Get agent performance trends over time with configurable granularity.
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    # IDOR check: the agent must be in the supervisor's entity scope
    await sup.require_agent(db, agent_profile_id)

    try:
        # Get agent name
        agent_row = await db.fetchrow(
            """
            SELECT u.full_name
            FROM agent_profiles ap
            JOIN users u ON ap.user_id = u.id
            WHERE ap.id = $1
            """,
            agent_profile_id
        )
        if not agent_row:
            raise HTTPException(status_code=404, detail="Agent not found")

        # Build date truncation based on granularity
        if granularity == "daily":
            trunc = "day"
            fmt = "YYYY-MM-DD"
        elif granularity == "weekly":
            trunc = "week"
            fmt = 'IYYY-"W"IW'
        else:  # monthly
            trunc = "month"
            fmt = "YYYY-MM"

        query = f"""
            SELECT
                TO_CHAR(DATE_TRUNC('{trunc}', a.assigned_at), '{fmt}') as period,
                COUNT(*) as processed,
                COUNT(*) FILTER (WHERE a.status = 'completed') as approved,
                COUNT(*) FILTER (WHERE a.status = 'rejected') as rejected,
                COALESCE(AVG(a.processing_duration_hours) FILTER (WHERE a.status = 'completed'), 0) as avg_processing_hours,
                COALESCE(
                    COUNT(*) FILTER (WHERE a.deadline_met = true)::float /
                    NULLIF(COUNT(*) FILTER (WHERE a.deadline IS NOT NULL AND a.status = 'completed'), 0),
                    0
                ) as sla_compliance_pct
            FROM assignments a
            WHERE a.agent_profile_id = $1
                AND a.assigned_at >= NOW() - MAKE_INTERVAL(days => $2)
            GROUP BY DATE_TRUNC('{trunc}', a.assigned_at)
            ORDER BY DATE_TRUNC('{trunc}', a.assigned_at) ASC
        """
        rows = await db.fetch(query, agent_profile_id, period_days)

        data_points = [
            AgentTrendPoint(
                period=row['period'],
                processed=row['processed'],
                approved=row['approved'],
                rejected=row['rejected'],
                avg_processing_hours=float(row['avg_processing_hours']),
                sla_compliance_pct=float(row['sla_compliance_pct']) * 100
            )
            for row in rows
        ]

        return AgentTrendsResponse(
            agent_id=str(agent_profile_id),
            agent_name=agent_row['full_name'],
            period_days=period_days,
            granularity=granularity,
            data_points=data_points
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching agent trends: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to fetch agent trends"
        )


# ============================================================================
# ENDPOINTS - BULK REASSIGN
# ============================================================================

class AgentAssignmentItem(BaseModel):
    """Minimal assignment info for reassign modal"""
    assignment_id: UUID
    request_id: str
    request_reference: Optional[str] = None
    workflow_code: Optional[str] = None
    status: str
    assigned_at: Optional[datetime] = None


class BulkReassignRequest(BaseModel):
    """Request body for bulk reassignment"""
    assignment_ids: List[UUID] = Field(..., min_length=1, max_length=50)
    target_agent_id: UUID
    reason: Optional[str] = Field(None, max_length=500)


class BulkReassignResult(BaseModel):
    """Result of bulk reassignment"""
    reassigned: int
    failed: int
    details: List[Dict[str, Any]]


@router.get("/agents/{agent_profile_id}/assignments", response_model=List[AgentAssignmentItem])
async def get_agent_assignments(
    agent_profile_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_workload"))
):
    """
    Get active assignments for a specific agent (for reassign modal).
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    # IDOR check: the agent must be in the supervisor's entity scope
    await sup.require_agent(db, agent_profile_id)

    rows = await db.fetch("""
        SELECT
            a.id as assignment_id,
            a.item_id::text as request_id,
            sr.reference as request_reference,
            sr.workflow_code,
            a.status,
            a.assigned_at
        FROM assignments a
        LEFT JOIN service_requests sr ON a.item_id = sr.id
        WHERE a.agent_profile_id = $1
          AND a.status IN ('assigned', 'in_progress')
        ORDER BY a.assigned_at DESC
    """, agent_profile_id)

    return [dict(row) for row in rows]


async def reassign_assignments(
    db, sup: Supervision, current_user, assignment_ids: List[UUID], target_agent_id: UUID, *,
    comment: Optional[str], default_label: str = "Reassigned", history_action: str = "reassigned",
    reason: str = "supervisor_decision",
) -> "tuple[transitions.AgentRef, List[Dict[str, str]]]":
    """Move open assignments to ``target_agent_id`` (shared by /supervisor/bulk/reassign
    and /assignments/{id}/reassign). Every assignment and the target must be in
    the caller's entity scope and site. A service request goes through the
    transition service (new assignment, request row, queue, history, four-eyes);
    another item (obligation processing) has no request row: its assignment
    moves. Returns the target and one status per assignment."""
    # BOLA 4b-2: every assignment and the target agent in the caller's entity scope
    await require_assignment_scope(db, current_user, assignment_ids, target_agent_id)
    # ... and in the caller's site (P8-3)
    await sup.require_assignments(db, assignment_ids)
    await sup.require_agent(db, target_agent_id, as_target=True)

    try:
        target = await transitions.resolve_agent(db, target_agent_id)
    except transitions.TransitionError:
        raise TranslatedException(ErrorCode.AGENT_NOT_FOUND)

    actor = await _actor_agent(db, current_user)
    performer_id = UUID(str(current_user.id))
    note = comment or f"{default_label} to {target.name}"

    rows = await db.fetch("""
        SELECT a.id, a.item_id, sr.id IS NOT NULL AS is_request
        FROM assignments a
        LEFT JOIN service_requests sr ON sr.id = a.item_id  -- by id: item_type is free text
        WHERE a.id = ANY($1::uuid[]) AND a.status IN ('assigned', 'in_progress', 'pending_review')
    """, assignment_ids)
    by_id = {row['id']: row for row in rows}

    details: List[Dict[str, str]] = []
    for aid in assignment_ids:
        row = by_id.get(aid)
        if not row:
            details.append({"assignment_id": str(aid), "status": "not_found_or_completed"})
            continue
        try:
            if row['is_request']:
                if not await target_handles_request(db, target, row['item_id']):
                    details.append({"assignment_id": str(aid), "status": "target_out_of_scope"})
                    continue
                await transitions.assign(
                    db, row['item_id'], target=target, actor_user_id=performer_id,
                    actor_profile_id=actor.profile_id if actor else None, reason=reason,
                    history_action=history_action, comment=note,
                )
            else:
                # Non service-request items (e.g. obligation processing) have
                # no queue / request row: move the assignment itself.
                await db.execute("""
                    UPDATE assignments
                    SET agent_profile_id = $2, reassigned_at = NOW(),
                        reassignment_reason = $5::reassignment_reason_enum,
                        reassignment_notes = $3, reassigned_to_profile_id = $2,
                        assigned_by_profile_id = $4, updated_at = NOW()
                    WHERE id = $1 AND status IN ('assigned', 'in_progress', 'pending_review')
                """, aid, target.profile_id, note, actor.profile_id if actor else None, reason)
            details.append({"assignment_id": str(aid), "status": "reassigned"})
        except transitions.TransitionError as exc:
            details.append({"assignment_id": str(aid), "status": exc.code})
    return target, details


@router.post("/bulk/reassign", response_model=BulkReassignResult)
async def bulk_reassign(
    body: BulkReassignRequest,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    # a write: the workload-management permission, not the read one (P8-3)
    _: None = Depends(permission_required("agent.manage_workload"))
):
    """
    Bulk reassign assignments from one agent to another.
    """
    logger = logging.getLogger(__name__)

    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    _, details = await reassign_assignments(
        db, sup, current_user, body.assignment_ids, body.target_agent_id,
        comment=body.reason, default_label="Bulk reassigned", history_action="bulk_reassigned",
    )
    reassigned = sum(1 for d in details if d["status"] == "reassigned")
    failed = len(body.assignment_ids) - reassigned

    logger.info(f"Bulk reassign by {current_user.email}: {reassigned} reassigned, {failed} failed")

    return BulkReassignResult(
        reassigned=reassigned,
        failed=failed,
        details=details
    )


# ============================================================================
# ENDPOINTS - SINGLE REQUEST REASSIGN (SUPERVISOR TAKEOVER)
# ============================================================================

class ReassignRequestBody(BaseModel):
    target_agent_id: UUID
    reason: Optional[str] = Field(None, max_length=500)


@router.post("/requests/{request_id}/reassign")
async def reassign_request(
    request_id: UUID,
    body: ReassignRequestBody,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("queue.assign"))
):
    """
    Reassign a single service request to another agent.
    Used by supervisors for takeover or manual reassignment.
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    # IDOR check: request and target agent in the supervisor's scope, and the
    # target able to open the request
    await sup.require_request(db, request_id)
    target = await _assignable_target(db, sup, current_user, body.target_agent_id)
    await require_target_handles(db, target, request_id)

    actor = await _actor_agent(db, current_user)
    reason_comment = body.reason or "supervisor_reassign"
    try:
        assignment_id = await transitions.assign(
            db, request_id, target=target, actor_user_id=UUID(str(current_user.id)),
            actor_profile_id=actor.profile_id if actor else None,
            escalated=False,  # escalated requests are assigned from the escalations view
            history_action="reassigned",
            comment=f"Reassigned to {target.name} by supervisor ({reason_comment})",
        )
    except transitions.TransitionError as exc:
        raise transitions.http_error(exc)

    logger.info(f"Request {request_id} reassigned to {body.target_agent_id} by {current_user.id}")

    return {"success": True, "assignment_id": str(assignment_id), "target_agent_name": target.name}


# ============================================================================
# ENDPOINTS - EXPORT ASSIGNMENTS
# ============================================================================

@router.get("/export/assignments")
async def export_assignments(
    format: str = Query("csv", pattern="^(csv)$"),
    period_days: int = Query(30, ge=1, le=365),
    agent_id: Optional[UUID] = None,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_workload"))
):
    """
    Export assignment data as CSV.
    """
    from fastapi.responses import StreamingResponse
    import csv
    import io

    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()

    try:
        query = """
            SELECT
                a.assigned_at::date as assignment_date,
                u.full_name as agent_name,
                sr.reference as request_reference,
                sr.workflow_code,
                a.status,
                COALESCE(a.processing_duration_hours, 0) as processing_hours,
                CASE WHEN a.deadline_met = true THEN 'Yes'
                     WHEN a.deadline_met = false THEN 'No'
                     ELSE 'N/A' END as sla_met
            FROM assignments a
            JOIN agent_profiles ap ON a.agent_profile_id = ap.id
            JOIN users u ON ap.user_id = u.id
            LEFT JOIN service_requests sr ON a.item_id = sr.id
            WHERE a.assigned_at >= NOW() - MAKE_INTERVAL(days => $1)
        """
        params: list = [period_days]
        query += f" AND {sup.agent_condition('ap', params)}"
        idx = len(params) + 1

        if agent_id:
            query += f" AND a.agent_profile_id = ${idx}"
            params.append(agent_id)
            idx += 1

        query += " ORDER BY a.assigned_at DESC"

        rows = await db.fetch(query, *params)

        # Generate CSV
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Date", "Agent", "Reference", "Workflow", "Status", "Processing Hours", "SLA Met"])
        for row in rows:
            writer.writerow([
                str(row['assignment_date']),
                row['agent_name'],
                row.get('request_reference') or '',
                row.get('workflow_code') or '',
                row['status'],
                f"{row['processing_hours']:.1f}",
                row['sla_met']
            ])

        output.seek(0)
        filename = f"assignments_export_{datetime.now().strftime('%Y%m%d')}.csv"

        logger.info(f"Assignments exported by supervisor {current_user.email}: {len(rows)} rows")

        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"}
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error exporting assignments: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to export assignments"
        )


# ============================================================================
# PHASE 2b - INTELLIGENCE ENDPOINTS
# ============================================================================


@router.get("/proficiency-overview", response_model=PaginatedProficiencyResponse)
async def get_proficiency_overview(
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_performance")),
):
    """
    Per-agent, per-workflow proficiency for all agents in supervisor scope (paginated).

    Uses agent_workflow_proficiency table (populated by feedback loop on completion/escalation).
    Scoped to the supervised entities (workflows and agents).
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    offset = (page - 1) * page_size
    # agents of the supervised entities (and site) only: a workflow can be shared
    params: list = [sup.workflow_codes]
    agents = sup.agent_condition("ap", params)
    total = await db.fetchval(f"""
        SELECT COUNT(*)
        FROM agent_workflow_proficiency awp
        JOIN agent_profiles ap ON ap.id = awp.agent_profile_id
        WHERE ($1::text[] IS NULL OR awp.workflow_code = ANY($1))
          AND {agents}
          AND ap.is_active = true
    """, *params)
    params += [page_size, offset]

    rows = await db.fetch(f"""
        SELECT
            awp.agent_profile_id,
            u.full_name AS agent_name,
            awp.workflow_code,
            awp.completions_total,
            awp.escalations_total,
            awp.success_rate,
            awp.avg_processing_hours,
            awp.completions_30d,
            awp.escalations_30d,
            awp.last_completed_at
        FROM agent_workflow_proficiency awp
        JOIN agent_profiles ap ON ap.id = awp.agent_profile_id
        JOIN users u ON u.id = ap.user_id
        WHERE ($1::text[] IS NULL OR awp.workflow_code = ANY($1))
          AND {agents}
          AND ap.is_active = true
        ORDER BY u.full_name, awp.workflow_code
        LIMIT ${len(params) - 1} OFFSET ${len(params)}
    """, *params)

    logger.info(
        f"Proficiency overview loaded: {len(rows)}/{total} entries "
        f"by supervisor {current_user.email}"
    )

    return PaginatedProficiencyResponse(
        items=[dict(r) for r in rows],
        total=total or 0,
        page=page,
        page_size=page_size
    )


@router.get("/anomalies")
async def get_anomalies(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("dashboard.view")),
):
    """
    Latest anomaly detection results from Redis cache.

    Populated by scheduled _anomaly_detection() cron (every 15 min).
    Cached with 24h TTL in key 'supervisor:anomalies:latest'.
    """
    cache = get_cache()
    data = await cache.get("supervisor:anomalies:latest")

    if data:
        logger.info(
            f"Anomalies fetched: {data.get('count', 0)} alerts "
            f"by supervisor {current_user.email}"
        )
        return data

    return {"detected_at": None, "anomalies": [], "count": 0}


@router.get("/skills-gap")
async def get_skills_gap(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("agent.view_performance")),
):
    """
    Identify workflow coverage gaps: workflows with demand but few/no specialists.

    A 'specialist' is an agent with >= 3 completions and >= 60% success rate.
    Coverage status:
    - critical: 0 specialists for a workflow with pending items
    - warning: only 1 specialist (single point of failure)
    - ok: 2+ specialists
    """
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    settings = get_settings()

    # Demand = open queue items of in-scope requests, by the request's workflow
    # (agent_work_queue.item_type is 'service_request', never a workflow code:
    # grouping by it reported a single 'service_request' row, or nothing once
    # scoped). Specialists = agents of the supervised entities.
    params: list = [settings.SPECIALIST_MIN_COMPLETIONS, settings.SPECIALIST_MIN_SUCCESS_RATE]
    in_scope = sup.request_condition("sr", params)
    agents = sup.agent_condition("ap", params)
    rows = await db.fetch(f"""
        WITH workflow_demand AS (
            SELECT sr.workflow_code, COUNT(*) AS pending_count
            FROM agent_work_queue q
            JOIN service_requests sr ON sr.id = q.item_id
            WHERE q.item_type = 'service_request'
              AND q.status IN ('pending', 'assigned')
              AND {in_scope}
            GROUP BY sr.workflow_code
        ),
        workflow_specialists AS (
            SELECT awp.workflow_code,
                   COUNT(DISTINCT awp.agent_profile_id) AS specialist_count,
                   ROUND(AVG(awp.success_rate)::numeric, 1) AS avg_success
            FROM agent_workflow_proficiency awp
            JOIN agent_profiles ap ON ap.id = awp.agent_profile_id
            WHERE awp.completions_total >= $1 AND awp.success_rate >= $2
              AND ap.is_active = true
              AND {agents}
            GROUP BY awp.workflow_code
        )
        SELECT
            wd.workflow_code,
            wd.pending_count,
            COALESCE(ws.specialist_count, 0) AS specialist_count,
            COALESCE(ws.avg_success, 0) AS avg_specialist_success,
            CASE
                WHEN COALESCE(ws.specialist_count, 0) = 0 THEN 'critical'
                WHEN ws.specialist_count = 1 THEN 'warning'
                ELSE 'ok'
            END AS coverage_status
        FROM workflow_demand wd
        LEFT JOIN workflow_specialists ws ON ws.workflow_code = wd.workflow_code
        ORDER BY COALESCE(ws.specialist_count, 0) ASC, wd.pending_count DESC
    """, *params)

    logger.info(
        f"Skills gap analysis: {len(rows)} workflows analyzed "
        f"by supervisor {current_user.email}"
    )

    return [dict(r) for r in rows]


# =========================================================================
# DEAD-LETTER VISIBILITY (Phase 3)
# =========================================================================


class DeadLetterItem(BaseModel):
    id: UUID
    service_request_id: Optional[UUID] = None
    request_reference: Optional[str] = None
    workflow_code: Optional[str] = None
    entity_code: Optional[str] = None
    retry_count: int = 0
    max_retries: Optional[int] = None
    last_error: Optional[str] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class DeadLetterPage(BaseModel):
    """Dispatch failures of the caller's scope (newest first, at most
    DEAD_LETTER_LIMIT listed, ``total`` counts all) and the actions the caller
    may take (each re-checked by its route)."""
    items: List[DeadLetterItem]
    total: int
    can_retry: bool = False
    can_rebalance: bool = False


DEAD_LETTER_LIMIT = 50


@router.get("/dead-letters", response_model=DeadLetterPage)
async def get_dead_letters(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("dashboard.view")),
    permission_service: PermissionService = Depends(get_permission_service),
):
    """
    Get dead-letter outbox items for supervisor visibility.

    Dead-letter items have exhausted all retry attempts and need manual
    investigation or retry by a supervisor. Scoped to the supervised entities.
    """
    sup = await resolve_supervision(db, current_user)
    params: list = []
    in_scope = sup.request_condition("ao", params)
    params.append(DEAD_LETTER_LIMIT)
    rows = await db.fetch(f"""
        SELECT
            ao.id, ao.service_request_id, ao.workflow_code, ao.entity_code,
            ao.retry_count, ao.max_retries, ao.last_error,
            ao.created_at, ao.updated_at,
            sr.reference AS request_reference,
            COUNT(*) OVER () AS total_count
        FROM assignment_outbox ao
        LEFT JOIN service_requests sr ON sr.id = ao.service_request_id
        WHERE ao.status = 'dead_letter' AND {in_scope}
        ORDER BY ao.updated_at DESC
        LIMIT ${len(params)}
    """, *params)

    user_id = str(current_user.id)
    can_retry = await permission_service.has_permission(user_id, "assignment.reassign", user=current_user)
    can_rebalance = await permission_service.has_permission(user_id, "agent.manage_workload", user=current_user)
    logger.info(f"Dead letters fetched: {len(rows)} items by supervisor {current_user.email}")
    return DeadLetterPage(
        items=[DeadLetterItem(**{k: v for k, v in dict(r).items() if k != "total_count"}) for r in rows],
        total=int(rows[0]["total_count"]) if rows else 0,
        can_retry=bool(can_retry), can_rebalance=bool(can_rebalance),
    )


@router.post("/dead-letters/{item_id}/retry")
async def retry_dead_letter(
    item_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_db_connection),
    _: None = Depends(permission_required("assignment.reassign")),
):
    """
    Reset a dead-letter item back to pending for retry.

    Resets retry_count to 0 and clears last_error so the outbox
    processor will pick it up on the next cycle.
    """
    # IDOR check: the outbox row must be in the supervisor's scope (the old
    # check looked the outbox id up in agent_work_queue: always 404)
    sup = await resolve_supervision(db, current_user)
    if not sup.is_admin:
        await sup.require_request_of(
            db, "SELECT entity_code, workflow_code, entity_location_id FROM assignment_outbox WHERE id = $1::uuid",
            item_id, not_found="Dead letter item not found or already retried",
        )

    result = await db.execute("""
        UPDATE assignment_outbox
        SET status = 'pending', retry_count = 0,
            next_retry_at = NOW(), last_error = NULL,
            updated_at = NOW()
        WHERE id = $1 AND status = 'dead_letter'
    """, item_id)

    if result == "UPDATE 0":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dead letter item not found or already retried",
        )

    logger.info(
        f"Dead letter {item_id} reset to pending "
        f"by supervisor {current_user.email}"
    )

    return {"message": "Item reset to pending for retry", "id": str(item_id)}
