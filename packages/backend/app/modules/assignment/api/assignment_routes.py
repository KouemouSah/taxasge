"""
Assignment Routes - /api/v1/assignments (P8-4)

Admin and supervisor operations on assignments. Every route resolves the
caller's supervision (app/modules/assignment/api/supervisor_routes.Supervision:
entity tree, workflows, forced site) so it reads and writes the same scope as
the /supervisor routes:
- an agent reads their own assignments only;
- a supervisor reads and acts within their entities (and site);
- anyone else (citizen, company, accountant accounts) is refused.

A service request is always changed through the transition service
(service_requests/services/request_transitions.py): assignment rows, the
request's assigned_to, the agent work queue and the history stay consistent.
Other items (obligation processing) have no request row: their assignment row
is the only state.
"""

from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.core.agent_scope import agent_handles
from app.core.database import get_db_connection
from app.core.errors import ErrorCode, TranslatedException
from app.modules.assignment.api.supervisor_routes import (
    Supervision,
    _assignable_target,
    _actor_agent,
    reassign_assignments,
    require_target_handles,
    resolve_supervision,
)
from app.modules.assignment.models.assignment_history import (
    Assignment,
    AssignmentStatus,
    ReassignmentReason,
)
from app.modules.assignment.repositories.assignment_repository import get_assignment_repository
from app.modules.assignment.services.assignment_scope import require_assignment_scope
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.permissions.middleware import require_permission
from app.modules.permissions.services.permission_service import (
    PermissionService,
    get_permission_service,
)
from app.modules.service_requests.services import request_transitions as transitions
from app.modules.users.models.user import UserResponse

import logging

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/assignments", tags=["assignments"])

_OPEN = transitions.OPEN_ASSIGNMENT_STATUSES


# ============================================================================
# REQUEST MODELS
# ============================================================================

class ManualAssignmentRequest(BaseModel):
    """Assign a service request to an agent (supervisor)."""
    item_id: UUID = Field(..., description="service_requests.id")
    item_type: str = Field("service_request", pattern="^service_request$",
                           description="Only service requests are assigned by hand")
    agent_profile_id: UUID = Field(..., description="agent_profiles.id of the target agent")
    priority_level: Optional[int] = Field(None, ge=1, le=10, description="1 (lowest) to 10 (highest)")
    notes: Optional[str] = Field(None, max_length=500)


class AutoAssignmentRequest(BaseModel):
    """Dispatch a service request to the best agent (rules, then scoring)."""
    item_id: UUID = Field(..., description="service_requests.id")
    item_type: str = Field("service_request", pattern="^service_request$")


class ReassignmentRequest(BaseModel):
    new_agent_profile_id: UUID = Field(..., description="agent_profiles.id of the new agent")
    reason: ReassignmentReason
    notes: Optional[str] = Field(None, max_length=500)


class UpdatePriorityRequest(BaseModel):
    priority_level: int = Field(..., ge=1, le=10, description="Priority 1-10")


class ExtendDeadlineRequest(BaseModel):
    additional_days: int = Field(..., ge=1, le=90)


class UpdateNotesRequest(BaseModel):
    notes: str = Field(..., max_length=5000)


class EligibleAgent(BaseModel):
    """An agent the assignment can be reassigned to (same rule as the write)."""
    agent_profile_id: UUID
    full_name: str
    email: Optional[str] = None
    entity_code: Optional[str] = None
    current_assignments: int = 0
    max_concurrent_assignments: int = 10
    capacity_percent: int = 0
    workload_status: str = "available"
    availability: str = "available"
    is_recommended: bool = False


# Candidates examined per call: the competence rule costs a scope query per agent
ELIGIBLE_AGENTS_LIMIT = 200


# ============================================================================
# HELPERS
# ============================================================================

async def _supervisor(db, current_user) -> Supervision:
    sup = await resolve_supervision(db, current_user)
    sup.require_supervisor()
    return sup


async def _require_request_item(db, item_id: UUID) -> None:
    """Only service requests are assigned through this API (obligations are
    routed by the OMS when they are paid)."""
    if not await db.fetchval("SELECT 1 FROM service_requests WHERE id = $1", item_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service request not found")


async def _open_assignment_of(db, request_id: UUID) -> Assignment:
    repo = get_assignment_repository(db)
    assignment_id = await db.fetchval(
        """
        SELECT id FROM assignments
        WHERE item_id = $1 AND status = ANY($2::assignment_status_enum[])
        ORDER BY assigned_at DESC LIMIT 1
        """,
        request_id, list(_OPEN),
    )
    assignment = await repo.get_by_id(db, assignment_id) if assignment_id else None
    if not assignment:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No open assignment")
    return assignment


async def _require_writable(db, current_user, assignment_id: UUID) -> Supervision:
    """Supervisor of the assignment's agent (entity) and site."""
    sup = await _supervisor(db, current_user)
    await require_assignment_scope(db, current_user, [assignment_id])
    await sup.require_assignments(db, [assignment_id])
    return sup


def _transition_error(exc: transitions.TransitionError):
    return transitions.http_error(exc)


# ============================================================================
# READ
# ============================================================================

@router.get("/assignable-items")
@require_permission("assignment.create")
async def get_assignable_items(
    tab: str = Query("unassigned", pattern="^(unassigned|escalated|active)$"),
    entity_code: Optional[str] = Query(None, description="Narrow to one entity of the scope"),
    entity_location_id: Optional[UUID] = Query(None, description="Narrow to one site"),
    search: Optional[str] = Query(None, max_length=100, description="Reference or citizen name"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """Service requests a supervisor can assign (unassigned), assign from the
    escalations view (escalated) or reassign (active), within their scope."""
    sup = await _supervisor(db, current_user)
    params: list = []
    conditions = [sup.request_condition("sr", params)]
    if entity_code:
        params.append(entity_code)
        conditions.append(f"sr.entity_code = ${len(params)}")
    if entity_location_id:
        params.append(str(entity_location_id))
        conditions.append(f"sr.entity_location_id = ${len(params)}::uuid")
    if search:
        params.append(f"%{search}%")
        conditions.append(f"(sr.reference ILIKE ${len(params)} OR u.full_name ILIKE ${len(params)})")
    scope_sql = " AND ".join(conditions)

    if tab == "unassigned":
        # what transitions.assign accepts: not escalated, review statuses, nobody on it
        params.append(list(transitions.REASSIGNABLE_STATUSES))
        state = (f"sr.status::text = ANY(${len(params)}::text[]) AND sr.escalated = false "
                 "AND NOT EXISTS (SELECT 1 FROM assignments oa WHERE oa.item_id = sr.id "
                 "AND oa.status IN ('assigned', 'in_progress', 'pending_review'))")
        select_state = ("'unassigned' AS assignment_state, NULL::text AS assigned_agent_name, "
                        "NULL::uuid AS current_assignment_id, NULL::uuid AS current_agent_profile_id")
        joins, order = "", "sr.created_at ASC"
    elif tab == "escalated":
        state = "sr.escalated = true"
        select_state = ("CASE WHEN sr.assigned_to IS NULL THEN 'pending' ELSE 'in_review' END AS assignment_state, "
                        "assigned_user.full_name AS assigned_agent_name, "
                        "NULL::uuid AS current_assignment_id, NULL::uuid AS current_agent_profile_id")
        joins = "LEFT JOIN users assigned_user ON assigned_user.id = sr.assigned_to"
        order = "sr.escalated_at DESC NULLS LAST, sr.created_at DESC"
    else:  # active
        state = "a.status IN ('assigned', 'in_progress', 'pending_review')"
        select_state = ("a.status::text AS assignment_state, agent_user.full_name AS assigned_agent_name, "
                        "a.id AS current_assignment_id, a.agent_profile_id AS current_agent_profile_id")
        joins = ("JOIN assignments a ON a.item_id = sr.id "
                 "LEFT JOIN agent_profiles ap ON ap.id = a.agent_profile_id "
                 "LEFT JOIN users agent_user ON agent_user.id = ap.user_id")
        order = "a.assigned_at DESC"

    base = f"""
        FROM service_requests sr
        LEFT JOIN users u ON u.id = sr.user_id
        LEFT JOIN entities e ON e.code = sr.entity_code
        {joins}
        WHERE {state} AND {scope_sql}
    """
    total = await db.fetchval(f"SELECT COUNT(*) {base}", *params) or 0
    rows = await db.fetch(
        f"""
        SELECT sr.id, sr.reference, sr.workflow_code, sr.entity_code, sr.status::text AS status,
               sr.created_at, u.full_name AS citizen_name, e.name AS entity_name, {select_state}
        {base}
        ORDER BY {order}
        LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}
        """,
        *params, page_size, (page - 1) * page_size,
    )
    items = [{
        "id": str(row["id"]),
        "reference": row["reference"],
        "workflow_code": row["workflow_code"],
        "entity_code": row["entity_code"],
        "status": row["status"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "citizen_name": row["citizen_name"] or "—",
        "entity_name": row["entity_name"] or row["entity_code"] or "—",
        "assignment_state": row["assignment_state"],
        "assigned_agent_name": row["assigned_agent_name"],
        "current_assignment_id": str(row["current_assignment_id"]) if row["current_assignment_id"] else None,
        "current_agent_profile_id": (str(row["current_agent_profile_id"])
                                     if row["current_agent_profile_id"] else None),
    } for row in rows]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@router.get("/available-agents-for-item/{entity_code}")
@require_permission("assignment.create")
async def get_available_agents_for_item(
    entity_code: str,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """Available agents of an entity of the caller's scope, best candidate
    first. A site supervisor gets the agents of their site and those without
    a site (they may receive a file of the site)."""
    sup = await _supervisor(db, current_user)
    if not sup.scope.allows_entity(entity_code):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Entity not found")
    params: list = [entity_code]
    site_sql = ""
    if sup.location_id:
        params.append(sup.location_id)
        site_sql = "AND (ap.entity_location_id IS NULL OR ap.entity_location_id = $2::uuid)"
    rows = await db.fetch(
        f"""
        SELECT ap.id AS agent_profile_id, u.full_name, u.email, ap.is_supervisor,
               aw.current_assignments, aw.max_concurrent_assignments,
               aw.workload_status::text AS workload_status, aw.availability::text AS availability,
               aw.success_rate, aw.avg_processing_time_hours
        FROM agent_profiles ap
        JOIN users u ON u.id = ap.user_id
        JOIN entities e ON e.id = ap.entity_id
        LEFT JOIN agent_workloads aw ON aw.agent_profile_id = ap.id
        WHERE e.code = $1 AND ap.is_active = true
          AND (aw.availability IS NULL OR aw.availability = 'available')
          {site_sql}
        ORDER BY COALESCE(aw.current_assignments, 0) ASC,
                 COALESCE(aw.success_rate, 100) DESC,
                 COALESCE(aw.avg_processing_time_hours, 999) ASC
        """,
        *params,
    )
    agents = []
    for i, row in enumerate(rows):
        current = row["current_assignments"] or 0
        max_cap = row["max_concurrent_assignments"] or 10
        agents.append({
            "agent_profile_id": str(row["agent_profile_id"]),
            "full_name": row["full_name"] or row["email"] or "—",
            "email": row["email"],
            "is_supervisor": row["is_supervisor"],
            "current_assignments": current,
            "max_concurrent_assignments": max_cap,
            "workload_status": row["workload_status"] or "available",
            "availability": row["availability"] or "available",
            "success_rate": float(row["success_rate"]) if row["success_rate"] is not None else None,
            "avg_processing_hours": (float(row["avg_processing_time_hours"])
                                     if row["avg_processing_time_hours"] is not None else None),
            "capacity_percent": round(current / max_cap * 100) if max_cap > 0 else 0,
            "is_recommended": i == 0,
        })
    return {"agents": agents, "entity_code": entity_code}


@router.get("/{assignment_id}/eligible-agents", response_model=List[EligibleAgent])
@require_permission("assignment.reassign")
async def get_eligible_agents(
    assignment_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """Agents an open assignment can be reassigned to: in the caller's scope
    (entity tree, site), active, not the current assignee and, for a service
    request, able to open it (entity or workflow, site) - the exact rule
    PUT /{id}/reassign applies. Available agents first, least loaded first."""
    sup = await _require_writable(db, current_user, assignment_id)
    current = await db.fetchrow(
        """
        SELECT a.agent_profile_id, a.status::text AS status,
               sr.entity_code, sr.workflow_code, sr.entity_location_id, (sr.id IS NOT NULL) AS is_request
        FROM assignments a
        LEFT JOIN service_requests sr ON a.item_type = 'service_request' AND sr.id = a.item_id
        WHERE a.id = $1
        """,
        assignment_id,
    )
    if not current:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    if current["status"] not in _OPEN:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Assignment is not open")
    rows = await db.fetch(
        """
        SELECT ap.id, ap.user_id, ap.entity_location_id, e.code AS entity_code,
               COALESCE(NULLIF(u.full_name, ''), u.email, '-') AS full_name, u.email,
               COALESCE(aw.current_assignments, 0) AS current_assignments,
               COALESCE(aw.max_concurrent_assignments, 10) AS max_concurrent_assignments,
               COALESCE(aw.workload_status::text, 'available') AS workload_status,
               COALESCE(aw.availability::text, 'available') AS availability
        FROM agent_profiles ap
        JOIN users u ON u.id = ap.user_id
        LEFT JOIN entities e ON e.id = ap.entity_id
        LEFT JOIN agent_workloads aw ON aw.agent_profile_id = ap.id
        WHERE ap.is_active = true AND ap.id <> $1
          AND ($2::uuid[] IS NULL OR ap.entity_id = ANY($2::uuid[]))
          AND ($3::uuid IS NULL OR ap.entity_location_id IS NULL OR ap.entity_location_id = $3::uuid)
        ORDER BY (COALESCE(aw.availability::text, 'available') <> 'available'),
                 COALESCE(aw.current_assignments, 0), u.full_name
        LIMIT $4
        """,
        current["agent_profile_id"], sup.entity_ids, sup.location_id, ELIGIBLE_AGENTS_LIMIT,
    )
    agents: List[EligibleAgent] = []
    for row in rows:
        if current["is_request"] and not await agent_handles(db, current, row["entity_location_id"], row["user_id"]):
            continue
        cap = row["max_concurrent_assignments"] or 10
        agents.append(EligibleAgent(
            agent_profile_id=row["id"], full_name=row["full_name"], email=row["email"],
            entity_code=row["entity_code"], current_assignments=row["current_assignments"],
            max_concurrent_assignments=cap, capacity_percent=round(row["current_assignments"] / cap * 100),
            workload_status=row["workload_status"], availability=row["availability"],
        ))
    if agents and agents[0].availability == "available":
        agents[0].is_recommended = True
    return agents


@router.get("/{assignment_id}", response_model=Assignment)
@require_permission("assignment.view")
async def get_assignment(
    assignment_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """The assigned agent, or a supervisor of the assignment (entity and site)."""
    repo = get_assignment_repository(db)
    assignment = await repo.get_by_id(db, assignment_id)
    me = await _actor_agent(db, current_user)
    if not (assignment and me and assignment.agent_profile_id == me.profile_id):
        await _require_writable(db, current_user, assignment_id)
        if not assignment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    return assignment


@router.get("/", response_model=List[Assignment])
@require_permission("assignment.list")
async def list_assignments(
    agent_profile_id: Optional[UUID] = None,
    status_filter: Optional[AssignmentStatus] = None,
    item_id: Optional[UUID] = None,
    item_type: Optional[str] = Query(None, max_length=50),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """An agent lists their own assignments; a supervisor those of the agents
    of their scope (entity tree and site); anyone else is refused (accounts
    without an agent profile used to receive every assignment)."""
    sup = await resolve_supervision(db, current_user)
    entity_ids = sup.entity_ids
    location_id = sup.location_id
    if not sup.is_supervisor:
        me = await _actor_agent(db, current_user)
        if not me:
            raise TranslatedException(ErrorCode.SUPERVISOR_REQUIRED)
        agent_profile_id, entity_ids, location_id = me.profile_id, None, None
    repo = get_assignment_repository(db)
    return await repo.list_all(
        db,
        agent_profile_id=agent_profile_id,
        status=status_filter.value if status_filter else None,
        item_id=item_id,
        item_type=item_type,
        limit=limit,
        offset=offset,
        entity_ids=entity_ids,
        location_id=location_id,
    )


# ============================================================================
# WRITE - SERVICE REQUESTS (transition service)
# ============================================================================

@router.post("/manual", response_model=Assignment, status_code=status.HTTP_201_CREATED)
@require_permission("assignment.create")
async def create_manual_assignment(
    request: ManualAssignmentRequest,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """Give a service request of the scope to an agent of the scope able to
    open it. Same path as /supervisor/requests/{id}/reassign."""
    sup = await _supervisor(db, current_user)
    await _require_request_item(db, request.item_id)
    await sup.require_request(db, request.item_id)
    target = await _assignable_target(db, sup, current_user, request.agent_profile_id)
    await require_target_handles(db, target, request.item_id)
    actor = await _actor_agent(db, current_user)
    try:
        async with db.transaction():
            assignment_id = await transitions.assign(
                db, request.item_id, target=target, actor_user_id=UUID(str(current_user.id)),
                actor_profile_id=actor.profile_id if actor else None, method="manual",
                escalated=False, history_action="assigned",
                comment=request.notes or f"Assigned to {target.name} by supervisor",
            )
            if request.priority_level is not None:
                await get_assignment_repository(db).update_open(
                    db, assignment_id, priority_level=request.priority_level)
    except transitions.TransitionError as exc:
        raise _transition_error(exc)
    logger.info("Request %s assigned to %s by %s", request.item_id, target.profile_id, current_user.id)
    return await _open_assignment_of(db, request.item_id)


@router.post("/auto", response_model=Assignment, status_code=status.HTTP_201_CREATED)
@require_permission("assignment.auto_assign")
async def create_auto_assignment(
    request: AutoAssignmentRequest,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """Dispatch an unassigned service request of the scope: entity rules first,
    then multi-criteria scoring (the same dispatch as on submission)."""
    sup = await _supervisor(db, current_user)
    await _require_request_item(db, request.item_id)
    await sup.require_request(db, request.item_id)
    try:
        target = await transitions.auto_assign(db, request.item_id)
    except transitions.TransitionError as exc:
        raise _transition_error(exc)
    if not target:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                            detail="No agent available, or the request is not waiting for an agent")
    return await _open_assignment_of(db, request.item_id)


@router.put("/{assignment_id}/reassign", response_model=Assignment)
@require_permission("assignment.reassign")
async def reassign_assignment(
    assignment_id: UUID,
    request: ReassignmentRequest,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """Move an open assignment to another agent of the scope. A service
    request gets a new assignment (the old one is closed as reassigned)."""
    sup = await _require_writable(db, current_user, assignment_id)
    # An assignment the agent already works on needs the critical permission
    # (supervisors are granted it within their entity; an override can revoke it).
    current = await db.fetchval("SELECT status::text FROM assignments WHERE id = $1", assignment_id)
    if current == "in_progress" and not await permission_service.has_permission(
        str(current_user.id), "assignment.reassign_in_progress", user=current_user
    ):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Reassigning an in-progress assignment requires 'assignment.reassign_in_progress'")
    _, details = await reassign_assignments(
        db, sup, current_user, [assignment_id], request.new_agent_profile_id,
        comment=request.notes, reason=request.reason.value,
    )
    outcome = details[0]["status"]
    if outcome == "not_found_or_completed":
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Assignment is not open")
    if outcome == "target_out_of_scope":
        raise TranslatedException(ErrorCode.TARGET_AGENT_OUT_OF_SCOPE)
    item_id = await db.fetchval("SELECT item_id FROM assignments WHERE id = $1", assignment_id)
    if outcome != "reassigned":
        raise _transition_error(transitions.TransitionError(outcome, outcome))
    if await db.fetchval("SELECT 1 FROM service_requests WHERE id = $1", item_id):
        return await _open_assignment_of(db, item_id)
    return await get_assignment_repository(db).get_by_id(db, assignment_id)


@router.delete("/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT)
@require_permission("assignment.cancel")
async def cancel_assignment(
    assignment_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    """Take an open assignment away from its agent. A service request goes
    back to dispatch (another agent); another item's assignment is cancelled."""
    await _require_writable(db, current_user, assignment_id)
    row = await db.fetchrow(
        """
        SELECT a.item_id, a.status::text AS status, sr.id IS NOT NULL AS is_request
        FROM assignments a LEFT JOIN service_requests sr ON sr.id = a.item_id
        WHERE a.id = $1
        """,
        assignment_id,
    )
    if not row or row["status"] not in _OPEN:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Assignment is not open")
    if row["is_request"]:
        try:
            await transitions.unassign(db, row["item_id"], actor_user_id=UUID(str(current_user.id)),
                                       reason="cancelled from the assignments admin")
        except transitions.TransitionError as exc:
            raise _transition_error(exc)
    else:
        await db.execute(
            """
            UPDATE assignments SET status = 'cancelled', updated_at = NOW()
            WHERE id = $1 AND status IN ('assigned', 'in_progress', 'pending_review')
            """,
            assignment_id,
        )
    logger.info("Assignment %s cancelled by %s", assignment_id, current_user.id)


# ============================================================================
# WRITE - ASSIGNMENT METADATA (open assignments only)
# ============================================================================

async def _update_open(db, current_user, assignment_id: UUID, **changes) -> Assignment:
    await _require_writable(db, current_user, assignment_id)
    updated = await get_assignment_repository(db).update_open(db, assignment_id, **changes)
    if not updated:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Assignment is not open")
    return updated


@router.patch("/{assignment_id}/priority", response_model=Assignment)
@require_permission("assignment.update_priority")
async def update_priority(
    assignment_id: UUID,
    request: UpdatePriorityRequest,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    return await _update_open(db, current_user, assignment_id, priority_level=request.priority_level)


@router.patch("/{assignment_id}/deadline", response_model=Assignment)
@require_permission("assignment.extend_deadline")
async def extend_deadline(
    assignment_id: UUID,
    request: ExtendDeadlineRequest,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    return await _update_open(db, current_user, assignment_id, extend_days=request.additional_days)


@router.patch("/{assignment_id}/notes", response_model=Assignment)
@require_permission("assignment.update_notes")
async def update_notes(
    assignment_id: UUID,
    request: UpdateNotesRequest,
    current_user: UserResponse = Depends(get_current_user),
    permission_service: PermissionService = Depends(get_permission_service),
    db=Depends(get_db_connection),
):
    return await _update_open(db, current_user, assignment_id, notes=request.notes)
