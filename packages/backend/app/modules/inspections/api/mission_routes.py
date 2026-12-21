"""Mission Routes — API endpoints for field mission planning.

Prefix: /api/v1/inspections/missions

9 endpoints for supervisor mission planning + agent availability.
"""

import logging
from typing import Optional, get_args
from uuid import UUID
from datetime import date

import asyncpg
from fastapi import APIRouter, HTTPException, Depends, Query
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.users.models.user import UserResponse
from app.modules.permissions.middleware.permission_middleware import (
    permission_required,
)
from app.modules.inspections.models.mission import (
    MissionCreate,
    MissionUpdate,
    MissionAgentBatchAssign,
    MissionCompleteRequest,
    MyMissionStatusUpdate,
    AgentStatusUpdate,
    MissionResponse,
    MissionListResponse,
    MissionListItem,
    ZoneSuggestion,
    AgentAvailability,
)
from app.modules.inspections.models.planning import (
    MissionTemplateCreate,
    MissionTemplateUpdate,
    Recurrence,
)
from app.modules.inspections.services.mission_service import (
    MissionService,
)
from app.modules.inspections.services.field_scope import (
    FieldError,
    ensure_in_scope,
    location_filter,
    to_http,
    user_lang,
    pdf_language,
)
from app.modules.inspections.services.inspection_service import InspectionService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inspections/missions", tags=["Inspection Missions"])


# ============================================================
# Static paths BEFORE /{id}
# ============================================================


@router.get("/mine")
async def list_my_missions(
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_own")),
):
    """Agent: my missions of today / upcoming (and in-progress ones not yet
    closed), with my zones, target, progress and the team (M2)."""
    items = await MissionService.list_my_missions(db, UUID(current_user.id))
    return {"items": items, "total": len(items)}


@router.put("/mine/{mission_id}/status")
async def update_my_mission_status(
    mission_id: UUID,
    data: MyMissionStatusUpdate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_own")),
):
    """Agent: start (active) or end (completed) my participation (M2)."""
    try:
        async with db.transaction():
            return await MissionService.update_my_status(
                db, UUID(current_user.id), mission_id, data.status,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/", status_code=201)
async def create_mission(
    data: MissionCreate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Create a new field mission."""
    try:
        async with db.transaction():
            result = await MissionService.create_mission(
                db, UUID(current_user.id), data.model_dump(),
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return result


@router.get("/")
async def list_missions(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    status: Optional[str] = Query(None),
    entity_location_id: Optional[UUID] = Query(None, description="Filter by site (main-office supervisors)"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_entity")),
):
    """List missions. Supervisors see entity-wide, agents see assigned."""
    try:
        items, total = await MissionService.list_missions(
            db, UUID(current_user.id),
            date_from=date_from, date_to=date_to,
            status=status, page=page, page_size=page_size,
            entity_location_id=entity_location_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return MissionListResponse(
        items=[MissionListItem(**i) for i in items],
        total=total,
    )


@router.get("/suggest-zones")
async def suggest_zones(
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Auto-suggest priority zones for mission planning."""
    try:
        zones = await MissionService.suggest_zones(
            db, UUID(current_user.id),
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return [ZoneSuggestion(**z) for z in zones]


@router.get("/agents/availability")
async def get_agents_availability(
    mission_date: date = Query(...),
    entity_location_id: Optional[UUID] = Query(None, description="Filter agents by location (prevents cross-site assignment)"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Get agent availability for a specific date.

    Pass entity_location_id to filter agents to a specific site.
    Without it, returns all agents across all locations of the entity.
    """
    try:
        agents = await MissionService.get_agents_availability(
            db, UUID(current_user.id), mission_date,
            entity_location_id=entity_location_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return [AgentAvailability(**a) for a in agents]


# ============================================================
# Templates (recurring missions)
# ============================================================


class TemplateRunRequest(BaseModel):
    """Body of POST /templates/{id}/run (was an unvalidated dict)."""
    mission_date: Optional[date] = None


async def _scoped_template(db, ctx, template_id: UUID, current_user, columns: str = "*"):
    """Template in the caller's entity AND site scope, else 404/403."""
    tpl = await db.fetchrow(
        f"SELECT {columns} FROM mission_templates WHERE id = $1", template_id,
    )
    if not tpl:
        raise HTTPException(status_code=404, detail="Template not found")
    try:
        ensure_in_scope(ctx, tpl["entity_id"], tpl["entity_location_id"])
    except FieldError as e:
        raise to_http(e, user_lang(current_user))
    return tpl


@router.get("/templates/options")
async def template_options(
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Referential of the template form (recurrences of the strict model,
    days of week 0 = Monday, day-of-month bounds): the screen no longer
    hard-codes them."""
    return {
        "recurrences": list(get_args(Recurrence)),
        "days_of_week": list(range(7)),
        "day_of_month": {"min": 1, "max": 28},
        "needs_day_of_week": ["weekly", "biweekly"],
        "needs_day_of_month": ["monthly"],
        "needs_anchor_date": ["biweekly"],
    }


@router.get("/templates")
async def list_templates(
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """List recurring mission templates for the supervisor's entity."""
    ctx = await InspectionService.resolve_inspector_context(db, UUID(current_user.id))
    rows = await db.fetch("""
        SELECT mt.*, u.first_name || ' ' || u.last_name AS created_by_name
        FROM mission_templates mt
        JOIN users u ON u.id = mt.created_by
        WHERE mt.entity_id = $1
          AND ($2::uuid IS NULL OR mt.entity_location_id = $2)
        ORDER BY mt.is_active DESC, mt.name
    """, ctx["entity_id"], location_filter(ctx))
    return [dict(r) for r in rows]


async def _validate_template_refs(db, ctx, location_id, zone_ids, agent_ids, current_user):
    """Zones exist; default agents are active field agents of the template's
    own site (M7: they used to be stored unchecked, so a template could
    auto-assign agents of another site)."""
    if zone_ids:
        n = await db.fetchval(
            "SELECT COUNT(*) FROM commerce_zones WHERE id = ANY($1::uuid[])", zone_ids,
        )
        if n != len(set(zone_ids)):
            raise HTTPException(status_code=422, detail="Some zone_ids are invalid")
    if agent_ids:
        ok = await db.fetchval("""
            SELECT COUNT(*) FROM agent_profiles
            WHERE user_id = ANY($1::uuid[]) AND entity_id = $2 AND entity_location_id = $3
              AND is_active = true AND COALESCE(is_supervisor, false) = false
        """, agent_ids, ctx["entity_id"], location_id)
        if ok != len(set(agent_ids)):
            raise to_http(FieldError("AGENT_NOT_IN_SITE"), user_lang(current_user))


@router.post("/templates", status_code=201)
async def create_template(
    data: MissionTemplateCreate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Create a recurring mission template (strict body, M7)."""
    ctx = await InspectionService.resolve_inspector_context(db, UUID(current_user.id))

    # Always the supervisor's own location — never a client-given one (OWASP A01).
    location_id = ctx.get("entity_location_id")
    if not location_id:
        raise HTTPException(
            status_code=422,
            detail="Cannot create template: supervisor has no entity_location_id"
        )
    await _validate_template_refs(
        db, ctx, location_id, data.zone_ids, data.default_agent_ids, current_user,
    )

    row = await db.fetchrow("""
        INSERT INTO mission_templates (
            entity_id, entity_location_id, created_by,
            name, recurrence, day_of_week, day_of_month, anchor_date,
            zone_ids, default_agent_ids, target_inspections_per_agent, notes
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
        RETURNING *
    """,
        ctx["entity_id"],
        location_id,
        UUID(current_user.id),
        data.name,
        data.recurrence,
        data.day_of_week,
        data.day_of_month,
        data.anchor_date or (date.today() if data.recurrence == "biweekly" else None),
        data.zone_ids,
        data.default_agent_ids,
        data.target_inspections_per_agent,
        data.notes,
    )
    return dict(row)


@router.put("/templates/{template_id}")
async def update_template(
    template_id: UUID,
    data: MissionTemplateUpdate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Update a mission template (strict body; the merged template is
    validated again: recurrence fields, zones, default agents of the site)."""
    ctx = await InspectionService.resolve_inspector_context(db, UUID(current_user.id))

    tpl = await _scoped_template(db, ctx, template_id, current_user)

    updates = data.model_dump(exclude_unset=True)
    if not updates:
        raise HTTPException(status_code=422, detail="No valid fields to update")

    merged = {**dict(tpl), **updates}
    try:
        MissionTemplateCreate(**{
            k: merged.get(k) for k in (
                "name", "recurrence", "day_of_week", "day_of_month", "anchor_date",
                "zone_ids", "default_agent_ids", "target_inspections_per_agent", "notes",
            )
        })
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await _validate_template_refs(
        db, ctx, tpl["entity_location_id"], merged.get("zone_ids"),
        merged.get("default_agent_ids"), current_user,
    )

    # Column names come from the Pydantic model fields, never from user input.
    cols = list(updates.keys())
    set_parts = [f"{col} = ${i+2}" for i, col in enumerate(cols)]
    vals = [updates[col] for col in cols]
    row = await db.fetchrow(
        f"UPDATE mission_templates SET {', '.join(set_parts)} WHERE id = $1 RETURNING *",
        template_id, *vals,
    )
    return dict(row) if row else {}


@router.delete("/templates/{template_id}", status_code=204)
async def delete_template(
    template_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Delete a mission template."""
    ctx = await InspectionService.resolve_inspector_context(db, UUID(current_user.id))

    await _scoped_template(
        db, ctx, template_id, current_user, "entity_id, entity_location_id",
    )

    await db.execute("DELETE FROM mission_templates WHERE id = $1", template_id)


@router.post("/templates/{template_id}/run")
async def run_template(
    template_id: UUID,
    data: Optional[TemplateRunRequest] = None,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Manually run a template to create a mission for a specific date.

    Several missions may exist per site and day (one per team/zone); a
    template creates at most ONE per date (unique template_id+date, shared
    with the scheduler's automatic run).
    """
    from datetime import timedelta as td

    ctx = await InspectionService.resolve_inspector_context(db, UUID(current_user.id))
    tpl = await _scoped_template(db, ctx, template_id, current_user)
    if not tpl["is_active"]:
        raise HTTPException(status_code=422, detail="Template is inactive")

    mission_date = (data.mission_date if data else None) or (date.today() + td(days=1))
    if mission_date < date.today():
        raise HTTPException(status_code=422, detail="Cannot create mission in the past")

    try:
        async with db.transaction():
            mission = await db.fetchrow("""
                INSERT INTO field_missions (
                    entity_id, entity_location_id, supervisor_id,
                    mission_date, title, notes, zone_ids, status, template_id
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, 'planned', $8)
                ON CONFLICT (template_id, mission_date)
                    WHERE template_id IS NOT NULL DO NOTHING
                RETURNING *
            """,
                tpl["entity_id"], tpl["entity_location_id"],
                UUID(current_user.id), mission_date,
                f"{tpl['name']} ({mission_date.isoformat()})",
                tpl["notes"], tpl["zone_ids"], template_id,
            )
            if not mission:
                raise HTTPException(
                    status_code=409,
                    detail=f"This template already created a mission on {mission_date}",
                )

            # Auto-assign default agents — same site as the template, active
            # field agents, not already on a mission that day.
            assigned = 0
            for agent_id in sorted(tpl["default_agent_ids"] or [], key=str):
                await db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    f"field_mission_agent:{agent_id}:{mission_date}",
                )
                profile = await db.fetchrow("""
                    SELECT id FROM agent_profiles
                    WHERE user_id = $1 AND entity_id = $2
                      AND entity_location_id = $3
                      AND is_active = true AND is_supervisor = false
                """, agent_id, tpl["entity_id"], tpl["entity_location_id"])
                if not profile:
                    continue

                conflict = await db.fetchval("""
                    SELECT 1 FROM field_mission_agents fma
                    JOIN field_missions fm ON fm.id = fma.mission_id
                    WHERE fma.agent_id = $1 AND fm.mission_date = $2
                      AND fm.status IN ('planned', 'in_progress')
                """, agent_id, mission_date)
                if conflict:
                    continue

                await db.execute("""
                    INSERT INTO field_mission_agents (
                        mission_id, agent_id, agent_profile_id,
                        target_inspections, status
                    ) VALUES ($1, $2, $3, $4, 'assigned')
                """, mission["id"], agent_id, profile["id"],
                    tpl["target_inspections_per_agent"])
                assigned += 1

            # Update template tracking
            await db.execute("""
                UPDATE mission_templates
                SET last_created_at = NOW(), last_created_mission_id = $1
                WHERE id = $2
            """, mission["id"], template_id)
    except HTTPException:
        raise
    except asyncpg.PostgresError:
        # Internal detail stays in the logs, never in the response.
        logger.exception("run_template %s failed", template_id)
        raise HTTPException(status_code=500, detail="Failed to create mission")

    return {
        "mission_id": str(mission["id"]),
        "mission_date": str(mission_date),
        "agents_assigned": assigned,
        "template_name": tpl["name"],
    }


@router.post("/{mission_id}/auto-assign")
async def auto_assign_agents(
    mission_id: UUID,
    target_total: int = Query(50, ge=10, le=200, description="Total inspections target"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Propose optimal agent assignments for a mission using scoring algorithm.

    Returns ranked list of agents with scores. Supervisor reviews and confirms
    via POST /missions/{id}/agents to finalize the assignment.
    """
    from app.modules.inspections.services.mission_auto_assigner import MissionAutoAssigner

    try:
        mission = await MissionService.get_mission(
            db, UUID(current_user.id), mission_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))

    if mission["status"] not in ("planned", "in_progress"):
        raise HTTPException(
            status_code=422,
            detail=f"Cannot auto-assign to mission in status '{mission['status']}'"
        )

    proposed = await MissionAutoAssigner.propose_assignments(
        db,
        mission_id=mission_id,
        entity_id=mission["entity_id"],
        entity_location_id=mission["entity_location_id"],
        zone_ids=mission.get("zone_ids"),
        target_total=target_total,
    )

    return {
        "mission_id": str(mission_id),
        "target_total": target_total,
        "agents_proposed": len(proposed),
        "proposals": proposed,
    }


# ============================================================
# Dynamic paths — /{mission_id}
# ============================================================


@router.get("/{mission_id}")
async def get_mission(
    mission_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_entity")),
):
    """Get mission detail — IDOR-protected via service layer."""
    try:
        result = await MissionService.get_mission(
            db, UUID(current_user.id), mission_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return MissionResponse(**result)


@router.put("/{mission_id}")
async def update_mission(
    mission_id: UUID,
    data: MissionUpdate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Update mission details (title, notes, zones, status)."""
    try:
        async with db.transaction():
            result = await MissionService.update_mission(
                db, UUID(current_user.id), mission_id,
                data.model_dump(exclude_unset=True),
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return result


@router.post("/{mission_id}/agents", status_code=201)
async def assign_agents(
    mission_id: UUID,
    data: MissionAgentBatchAssign,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Batch assign agents to a mission."""
    try:
        async with db.transaction():
            agents = await MissionService.assign_agents(
                db, UUID(current_user.id), mission_id,
                [a.model_dump() for a in data.agents],
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return agents


@router.delete("/{mission_id}/agents/{agent_id}", status_code=204)
async def remove_agent(
    mission_id: UUID,
    agent_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Remove an agent from a mission."""
    try:
        async with db.transaction():
            success = await MissionService.remove_agent(
                db, UUID(current_user.id), mission_id, agent_id,
            )
        if not success:
            raise HTTPException(status_code=404, detail="Agent not found in mission")
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/{mission_id}/complete")
async def complete_mission(
    mission_id: UUID,
    data: MissionCompleteRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Complete a mission. Open inspections → 409 with the list unless
    force=true with a reason; pending field cash is returned in warnings."""
    try:
        async with db.transaction():
            result = await MissionService.complete_mission(
                db, UUID(current_user.id), mission_id,
                notes=data.notes,
                force=data.force,
                force_reason=data.force_reason,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return result


@router.put("/{mission_id}/agents/{agent_id}/status")
async def update_agent_mission_status(
    mission_id: UUID,
    agent_id: UUID,
    data: AgentStatusUpdate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.manage_missions")),
):
    """Update an agent's status within a mission (absent, active, etc.)."""
    try:
        async with db.transaction():
            result = await MissionService.update_agent_status(
                db, UUID(current_user.id), mission_id, agent_id,
                new_status=data.status.value,
                reason=data.reason,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return result


@router.get("/{mission_id}/stats")
async def get_mission_stats(
    mission_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_reports")),
):
    """M6: planned vs visited companies, outcomes, off-site visits, photo
    evidence, MED, seals and field cash of one mission (supervisor, scoped)."""
    from app.modules.inspections.models.analytics import MissionFieldStatsResponse
    from app.modules.inspections.services.mission_stats_service import MissionStatsService

    try:
        ctx = await InspectionService.resolve_inspector_context(db, UUID(current_user.id))
        stats = await MissionStatsService.mission_stats(db, ctx, mission_id)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return MissionFieldStatsResponse(**stats)


@router.get("/{mission_id}/report")
async def download_mission_report(
    mission_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_reports")),
):
    """Download mission completion report as PDF."""
    from app.modules.inspections.services.inspection_pdf_service import (
        inspection_pdf_service,
    )

    try:
        mission = await MissionService.get_mission(
            db, UUID(current_user.id), mission_id,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))

    lang = user_lang(current_user)
    if mission["status"] != "completed":
        raise to_http(FieldError("MISSION_REPORT_NOT_READY"), lang)

    pdf_bytes = await inspection_pdf_service.generate_mission_report(
        db, str(mission_id), language=pdf_language(current_user),
    )

    filename = f"mission_report_{mission['mission_date']}_{str(mission_id)[:8]}.pdf"
    return StreamingResponse(
        iter([pdf_bytes]),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
