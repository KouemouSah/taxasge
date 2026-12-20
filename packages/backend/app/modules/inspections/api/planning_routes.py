"""Field control planning routes (phase M7).

Prefix: /api/v1/inspections/planning

Supervisors (inspection.manage_missions): risk list, coverage, weekly plan
proposal (generate / edit / approve / discard), agent absences.
Agents (inspection.view_own): the ordered companies of their mission
(itinerary). A plan is never approved automatically.
"""

import logging
from datetime import date, timedelta
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.inspections.models.planning import (
    AbsenceCreate,
    PlanDraftGenerate,
    PlanItemAdd,
    PlanItemUpdate,
)
from app.modules.inspections.services.field_planning_service import (
    ABSENCE_REASONS,
    FieldPlanningService,
)
from app.modules.inspections.services.field_scope import (
    FieldError,
    FieldScopeError,
    ensure_in_scope,
    to_http,
    user_lang,
)
from app.modules.inspections.services.inspection_service import InspectionService
from app.modules.inspections.services.planning_notify import notify_plan_approved
from app.modules.permissions.middleware.permission_middleware import permission_required
from app.modules.users.models.user import UserResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inspections/planning", tags=["Inspection Planning"])

_MANAGE = permission_required("inspection.manage_missions")


async def _ctx(db, current_user: UserResponse):
    try:
        return await FieldPlanningService.supervisor_ctx(db, UUID(current_user.id))
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.get("/risk")
async def risk_list(
    entity_location_id: Optional[UUID] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    """Licences of the site ranked by risk score, with the reasons."""
    ctx = await _ctx(db, current_user)
    try:
        site = await FieldPlanningService.site(db, ctx, entity_location_id)
        items = await FieldPlanningService.scored_licences(db, site)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return {"items": items[:limit], "total": len(items)}


@router.get("/coverage")
async def coverage(
    entity_location_id: Optional[UUID] = Query(None),
    limit: int = Query(20, ge=1, le=200),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    """Share of the site's licences controlled within FIELD_COVERAGE_DAYS."""
    ctx = await _ctx(db, current_user)
    try:
        return await FieldPlanningService.coverage(db, ctx, entity_location_id, limit)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.get("/drafts")
async def get_week_draft(
    week_start: date = Query(..., description="Any day of the week"),
    entity_location_id: Optional[UUID] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    """The proposal (draft or approved) of the week, or null."""
    ctx = await _ctx(db, current_user)
    try:
        draft = await FieldPlanningService.find_draft(db, ctx, week_start, entity_location_id)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return {"draft": draft}


@router.post("/drafts", status_code=201)
async def generate_draft(
    data: PlanDraftGenerate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    """Generate (or return / regenerate) the proposal of a site and week."""
    ctx = await _ctx(db, current_user)
    try:
        return await FieldPlanningService.generate_draft(
            db, ctx, week=data.week_start, location_id=data.entity_location_id,
            regenerate=data.regenerate, generated_by="user", user_id=UUID(current_user.id),
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.patch("/drafts/{draft_id}/items/{item_id}")
async def update_item(
    draft_id: UUID,
    item_id: UUID,
    data: PlanItemUpdate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    ctx = await _ctx(db, current_user)
    try:
        return await FieldPlanningService.update_item(
            db, ctx, draft_id, item_id, agent_id=data.agent_id, planned_date=data.planned_date,
            removed=data.removed, planned_order=data.planned_order,
            clear_assignment=data.clear_assignment,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/drafts/{draft_id}/items", status_code=201)
async def add_item(
    draft_id: UUID,
    data: PlanItemAdd,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    ctx = await _ctx(db, current_user)
    try:
        return await FieldPlanningService.add_item(
            db, ctx, draft_id, data.license_id, agent_id=data.agent_id, planned_date=data.planned_date,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/drafts/{draft_id}/approve")
async def approve_draft(
    draft_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    """Approve: one mission per planned day, agents and ordered targets.
    The agents are notified after commit."""
    ctx = await _ctx(db, current_user)
    try:
        result = await FieldPlanningService.approve(db, ctx, draft_id, UUID(current_user.id))
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    notify = result.pop("_notify", None)
    if notify:
        try:
            await notify_plan_approved(db, notify)
        except Exception as e:  # notifications are best effort, the plan is committed
            logger.warning("Plan approval notifications failed: %s", e)
    return result


@router.post("/drafts/{draft_id}/discard")
async def discard_draft(
    draft_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    ctx = await _ctx(db, current_user)
    try:
        return await FieldPlanningService.discard(db, ctx, draft_id, UUID(current_user.id))
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


# ------------------------------------------------------------ absences

@router.get("/absences")
async def list_absences(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    entity_location_id: Optional[UUID] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    ctx = await _ctx(db, current_user)
    d_from = date_from or date.today() - timedelta(days=7)
    d_to = date_to or d_from + timedelta(days=60)
    try:
        items = await FieldPlanningService.list_absences(db, ctx, entity_location_id, d_from, d_to)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    # Referential of the reasons (CHECK constraint of agent_absences).
    return {"items": items, "total": len(items), "reasons": list(ABSENCE_REASONS)}


@router.post("/absences", status_code=201)
async def create_absence(
    data: AbsenceCreate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    ctx = await _ctx(db, current_user)
    try:
        return await FieldPlanningService.create_absence(
            db, ctx, UUID(current_user.id), agent_id=data.agent_id, date_from=data.date_from,
            date_to=data.date_to, reason=data.reason, notes=data.notes,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.delete("/absences/{absence_id}", status_code=204)
async def cancel_absence(
    absence_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(_MANAGE),
):
    ctx = await _ctx(db, current_user)
    try:
        await FieldPlanningService.cancel_absence(db, ctx, UUID(current_user.id), absence_id)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


# ------------------------------------------------------------ itinerary

@router.get("/missions/{mission_id}/targets")
async def mission_targets(
    mission_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_own")),
):
    """Ordered companies of a mission. An assigned agent sees their own
    itinerary; a supervisor in scope sees every agent's."""
    uid = UUID(current_user.id)
    try:
        ctx = await InspectionService.resolve_inspector_context(db, uid)
        mission = await db.fetchrow(
            "SELECT id, entity_id, entity_location_id FROM field_missions WHERE id = $1", mission_id,
        )
        if not mission:
            raise FieldError("MISSION_NOT_FOUND")
        ensure_in_scope(ctx, mission["entity_id"], mission["entity_location_id"])
        if ctx.get("is_supervisor"):
            agent_filter = None
        else:
            member = await db.fetchval("""
                SELECT EXISTS (SELECT 1 FROM field_mission_agents
                               WHERE mission_id = $1 AND agent_id = $2)
            """, mission_id, uid)
            if not member:
                raise FieldScopeError("MISSION_NOT_ASSIGNED")
            agent_filter = uid
        items = await FieldPlanningService.mission_targets(db, mission_id, agent_filter)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    counts = {
        "total": len(items),
        "visited": sum(1 for i in items if i["status"] == "visited"),
        "planned": sum(1 for i in items if i["status"] == "planned"),
        "missed": sum(1 for i in items if i["status"] in ("missed", "replanned")),
    }
    return {"items": items, **counts}
