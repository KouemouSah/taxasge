"""Mission Service — Business logic for field mission planning.

Pattern: Static methods, validation, IDOR checks, audit trail.
Uses InspectionService.resolve_inspector_context for auth context.
"""

import logging
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple
from uuid import UUID

from app.core.events.event_bus import EventBus
from app.core.events.event_types import EventType
from app.modules.inspections.repositories.mission_repository import (
    MissionRepository,
)
from app.modules.inspections.services.inspection_service import (
    InspectionService, _log_audit,
)
from app.modules.inspections.services.field_scope import (
    FieldConflictError,
    FieldError,
    FieldScopeError,
    ensure_in_scope,
    location_filter as scope_location_filter,
)

logger = logging.getLogger(__name__)

# Field cash a mission's agents still hold: collected in the field and not
# counted by the supervisor yet (cash module E: accounting_status
# pending_remittance / remitted; a field_collected payment predating the
# module counts too). Shared by the mission completion (BLOCKING since E2)
# and the stale cleanup job.
_PENDING_FIELD_CASH_SQL = """
    SELECT sp.id, sp.payment_reference, sp.total_amount, sp.collected_by,
           sp.created_at, fi.id AS inspection_id, u.full_name AS agent_name,
           sp.accounting_status
    FROM service_payments sp
    JOIN field_inspections fi ON fi.id = sp.field_inspection_id
    LEFT JOIN users u ON u.id = sp.collected_by
    WHERE fi.mission_id = $1
      AND sp.collection_type = 'field'
      AND (
            sp.accounting_status IN ('pending_remittance', 'remitted')
            OR (sp.accounting_status IS NULL
                AND sp.workflow_status::text = 'field_collected')
          )
    ORDER BY sp.created_at
"""


async def pending_field_cash_for_mission(conn, mission_id: UUID) -> List[Dict]:
    """Field cash collected during the mission and not yet handed over."""
    rows = await conn.fetch(_PENDING_FIELD_CASH_SQL, mission_id)
    return [
        {
            "payment_id": str(r["id"]),
            "payment_reference": r["payment_reference"],
            "amount": float(r["total_amount"] or 0),
            "agent_id": str(r["collected_by"]) if r["collected_by"] else None,
            "agent_name": r["agent_name"],
            "inspection_id": str(r["inspection_id"]),
            "collected_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


async def open_inspections_for_mission(conn, mission_id: UUID) -> List[Dict]:
    rows = await conn.fetch("""
        SELECT fi.id, fi.agent_id, u.full_name AS agent_name,
               c.legal_name AS company_name, fi.inspection_date
        FROM field_inspections fi
        JOIN users u ON u.id = fi.agent_id
        JOIN companies c ON c.id = fi.company_id
        WHERE fi.mission_id = $1 AND fi.status = 'in_progress'
        ORDER BY fi.created_at
    """, mission_id)
    return [
        {
            "inspection_id": str(r["id"]),
            "agent_id": str(r["agent_id"]),
            "agent_name": r["agent_name"],
            "company_name": r["company_name"],
            "inspection_date": str(r["inspection_date"]),
        }
        for r in rows
    ]


async def _rule_int(conn, code: str, default: int) -> int:
    raw = await conn.fetchval(
        "SELECT rule_value FROM system_rules WHERE rule_code = $1 AND is_active = true",
        code,
    )
    try:
        return max(int(raw), 0) if raw is not None else default
    except (TypeError, ValueError):
        return default

# Valid status transitions via PUT. "completed" is NOT reachable here: a
# mission is closed through POST /complete, which syncs the agents' actual
# inspection counts and notifies (M1 — PUT used to bypass all of it).
VALID_TRANSITIONS = {
    "planned": {"in_progress", "cancelled"},
    "in_progress": {"cancelled"},
    "completed": set(),
    "cancelled": set(),
}


async def _scoped_mission(conn, ctx: Dict, mission_id: UUID, lock: bool = False) -> Dict:
    """The mission, if it is in the caller's entity AND site scope.

    lock=True takes the row lock first (FOR UPDATE) so capacity and
    status checks hold until the transaction ends.
    """
    if lock:
        exists = await conn.fetchval(
            "SELECT id FROM field_missions WHERE id = $1 FOR UPDATE", mission_id,
        )
        if not exists:
            raise FieldError("MISSION_NOT_FOUND")
    mission = await MissionRepository.get_by_id(conn, mission_id)
    if not mission:
        raise FieldError("MISSION_NOT_FOUND")
    ensure_in_scope(ctx, mission["entity_id"], mission["entity_location_id"])
    return mission


class MissionService:
    """Business logic for field mission planning."""

    @staticmethod
    async def _resolve_zone_names(conn, zone_ids: Optional[List[UUID]]) -> str:
        """Resolve zone UUIDs to comma-separated names for notifications."""
        if not zone_ids:
            return ""
        rows = await conn.fetch(
            "SELECT name_es FROM commerce_zones WHERE id = ANY($1::uuid[])",
            zone_ids,
        )
        return ", ".join(r["name_es"] for r in rows)

    @staticmethod
    async def _get_supervisor_info(conn, user_id: UUID) -> Dict:
        """Get supervisor name and email for notifications."""
        row = await conn.fetchrow(
            "SELECT first_name, last_name, email, phone_number, preferred_language "
            "FROM users WHERE id = $1",
            user_id,
        )
        if not row:
            return {}
        return {
            "supervisor_name": f"{row['first_name']} {row['last_name']}".strip(),
            "user_email": row["email"],
            "user_phone": row["phone_number"],
            "preferred_language": row["preferred_language"] or "es",
        }

    # ============================================================
    # CREATE
    # ============================================================

    @staticmethod
    async def create_mission(conn, user_id: UUID, data: Dict) -> Dict:
        """Create a new field mission.

        Requires supervisor with manage_missions permission.
        """
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        if not ctx["is_supervisor"]:
            raise ValueError("Only supervisors can create missions")

        # Verify manage_missions permission
        has_perm = await conn.fetchval("""
            SELECT EXISTS(
                SELECT 1 FROM role_permissions rp
                JOIN permissions p ON p.id = rp.permission_id
                JOIN users u ON u.role_id = rp.role_id
                WHERE u.id = $1 AND p.name = 'inspection.manage_missions'
            )
        """, user_id)
        if not has_perm:
            raise ValueError("Missing permission: inspection.manage_missions")

        # Auto-resolve entity_location_id from supervisor profile if not provided
        entity_location_id = data.get("entity_location_id")
        if not entity_location_id:
            entity_location_id = ctx.get("entity_location_id")
            if not entity_location_id:
                raise ValueError(
                    "entity_location_id not provided and could not be resolved from profile"
                )
            data["entity_location_id"] = entity_location_id

        # Validate entity_location_id belongs to supervisor's entity
        location = await conn.fetchrow("""
            SELECT id, entity_id FROM entity_locations
            WHERE id = $1
        """, data["entity_location_id"])

        if not location:
            raise ValueError(
                f"Entity location {data['entity_location_id']} not found"
            )
        if location["entity_id"] != ctx["entity_id"]:
            raise ValueError(
                "Entity location does not belong to your entity"
            )
        # Site-bound supervisors only plan missions for their own site.
        ensure_in_scope(ctx, location["entity_id"], location["id"])

        # Validate zone_ids exist in commerce_zones if provided
        zone_ids = data.get("zone_ids")
        if zone_ids:
            zone_count = await conn.fetchval("""
                SELECT COUNT(*) FROM commerce_zones
                WHERE id = ANY($1::uuid[])
            """, zone_ids)
            if zone_count != len(zone_ids):
                raise ValueError(
                    f"Some zone_ids are invalid: expected {len(zone_ids)} "
                    f"zones, found {zone_count}"
                )

        # Validate mission_date is today or in the future
        mission_date = data["mission_date"]
        if isinstance(mission_date, str):
            mission_date = date.fromisoformat(mission_date)
        if mission_date < date.today():
            raise ValueError(
                "Mission date cannot be in the past"
            )

        mission = await MissionRepository.create(conn, {
            "entity_id": ctx["entity_id"],
            "entity_location_id": data["entity_location_id"],
            "supervisor_id": user_id,
            "mission_date": mission_date,
            "title": data.get("title"),
            "notes": data.get("notes"),
            "zone_ids": zone_ids,
            "status": "planned",
        })

        await _log_audit(
            conn, user_id, "mission.created", "field_mission",
            str(mission["id"]), {
                "mission_date": str(mission_date),
                "title": data.get("title"),
            },
        )

        # Return enriched mission
        return await MissionRepository.get_by_id(conn, mission["id"])

    # ============================================================
    # READ
    # ============================================================

    @staticmethod
    async def get_mission(
        conn, user_id: UUID, mission_id: UUID,
    ) -> Dict:
        """Get a single mission with agents."""
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        mission = await _scoped_mission(conn, ctx, mission_id)

        agents = await MissionRepository.get_mission_agents(conn, mission_id)
        mission["agents"] = agents

        return mission

    @staticmethod
    async def list_missions(
        conn, user_id: UUID, **filters,
    ) -> Tuple[List[Dict], int]:
        """List missions for the user's entity.

        Non-main-office supervisors only see their own location's missions.
        Main-office supervisors see all locations (read-only for other sites).
        """
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        # One scope rule (field_scope): city-scoped entities and
        # non-main-office users are bound to their site — asking for another
        # site is refused (it used to be honoured as given).
        site = scope_location_filter(ctx, filters.get("entity_location_id"))

        return await MissionRepository.list_by_entity(
            conn, ctx["entity_id"],
            entity_location_id=site,
            date_from=filters.get("date_from"),
            date_to=filters.get("date_to"),
            status=filters.get("status"),
            page=filters.get("page", 1),
            page_size=filters.get("page_size", 20),
        )

    # ============================================================
    # UPDATE
    # ============================================================

    @staticmethod
    async def update_mission(
        conn, user_id: UUID, mission_id: UUID, data: Dict,
    ) -> Dict:
        """Update a mission (supervisor only)."""
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        if not ctx["is_supervisor"]:
            raise ValueError("Only supervisors can update missions")

        mission = await _scoped_mission(conn, ctx, mission_id, lock=True)

        # Validate status transitions
        new_status = data.get("status")
        if new_status == "completed":
            raise FieldError("MISSION_COMPLETE_VIA_ENDPOINT")
        if new_status:
            current_status = mission["status"]
            allowed = VALID_TRANSITIONS.get(current_status, set())
            if new_status not in allowed:
                raise ValueError(
                    f"Invalid status transition: '{current_status}' -> "
                    f"'{new_status}'. Allowed: {allowed or 'none'}"
                )

            # Set started_at when transitioning to in_progress
            if new_status == "in_progress":
                data["started_at"] = datetime.now(timezone.utc)

        updated = await MissionRepository.update(conn, mission_id, data)

        await _log_audit(
            conn, user_id, "mission.updated", "field_mission",
            str(mission_id), {
                "changes": list(data.keys()),
                "new_status": new_status,
            },
        )

        # Publish status change events
        if new_status in ("in_progress", "cancelled"):
            agents = await MissionRepository.get_mission_agents(conn, mission_id)
            zone_names = await MissionService._resolve_zone_names(
                conn, mission.get("zone_ids"),
            )
            event_type = (
                EventType.MISSION_STARTED if new_status == "in_progress"
                else EventType.MISSION_CANCELLED
            )
            for agent in agents:
                agent_row = await conn.fetchrow(
                    "SELECT first_name, last_name, email, phone_number, preferred_language "
                    "FROM users WHERE id = $1",
                    agent["agent_id"],
                )
                if agent_row:
                    EventBus.publish_nowait(event_type, {
                        "user_id": str(agent["agent_id"]),
                        "user_email": agent_row["email"],
                        "user_phone": agent_row["phone_number"],
                        "preferred_language": agent_row["preferred_language"] or "es",
                        "agent_name": f"{agent_row['first_name']} {agent_row['last_name']}".strip(),
                        "mission_id": str(mission_id),
                        "mission_date": str(mission["mission_date"]),
                        "mission_title": mission.get("title") or str(mission["mission_date"]),
                        "zone_names": zone_names,
                        "target_inspections": str(agent.get("target_inspections", 10)),
                        "agent_count": str(len(agents)),
                    })

        return updated

    # ============================================================
    # AGENTS
    # ============================================================

    @staticmethod
    async def assign_agents(
        conn, user_id: UUID, mission_id: UUID, agents: List[Dict],
    ) -> List[Dict]:
        """Assign agents to a mission."""
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        if not ctx["is_supervisor"]:
            raise ValueError("Only supervisors can assign agents")

        # Row lock: two supervisors assigning at once see each other's
        # agents in the capacity count below.
        mission = await _scoped_mission(conn, ctx, mission_id, lock=True)

        # Validate mission is planned or in_progress
        if mission["status"] not in ("planned", "in_progress"):
            raise ValueError(
                f"Cannot assign agents to mission in status "
                f"'{mission['status']}'. Must be 'planned' or 'in_progress'."
            )

        # Validate agents belong to the same entity AND location
        agent_ids = [a["agent_id"] for a in agents]
        mission_location_id = mission["entity_location_id"]

        agent_locations = await conn.fetch("""
            SELECT id, user_id, entity_location_id, is_active
            FROM agent_profiles
            WHERE user_id = ANY($1::uuid[])
              AND entity_id = $2
        """, agent_ids, ctx["entity_id"])

        # agent_profile_id is client input: it must be THE profile of that
        # agent in this entity (it used to be stored as given).
        profiles = {r["user_id"]: r["id"] for r in agent_locations}
        for a in agents:
            if a["agent_id"] in profiles and str(profiles[a["agent_id"]]) != str(a["agent_profile_id"]):
                raise FieldError("AGENT_PROFILE_MISMATCH")

        found_ids = {r["user_id"] for r in agent_locations}
        missing = [str(a) for a in agent_ids if a not in found_ids]
        if missing:
            raise ValueError(
                f"Agents not found in this entity: {', '.join(missing)}"
            )

        inactive = [str(r["user_id"]) for r in agent_locations if not r["is_active"]]
        if inactive:
            raise ValueError(
                f"Inactive agents cannot be assigned: {', '.join(inactive)}"
            )

        wrong_location = [
            str(r["user_id"]) for r in agent_locations
            if r["entity_location_id"] and r["entity_location_id"] != mission_location_id
        ]
        if wrong_location:
            raise ValueError(
                f"Cross-site assignment blocked: {len(wrong_location)} agent(s) "
                f"belong to a different location than this mission. "
                f"Agents: {', '.join(wrong_location)}"
            )

        # Check for scheduling conflicts (agent already on another mission
        # same day). Several missions per site and day are allowed (one per
        # team/zone), but one agent is in one team: a per-agent/day advisory
        # lock serialises concurrent assignments of the same agent.
        mission_date = mission["mission_date"]
        for aid in sorted(str(a) for a in agent_ids):
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"field_mission_agent:{aid}:{mission_date}",
            )
        conflicts = await conn.fetch("""
            SELECT fma.agent_id, fm.title, fm.id AS conflict_mission_id
            FROM field_mission_agents fma
            JOIN field_missions fm ON fm.id = fma.mission_id
            WHERE fma.agent_id = ANY($1::uuid[])
              AND fm.mission_date = $2
              AND fm.status IN ('planned', 'in_progress')
              AND fm.id != $3
        """, agent_ids, mission_date, mission_id)

        if conflicts:
            conflict_names = [
                f"{c['agent_id']} (mission: {c['title'] or str(c['conflict_mission_id'])[:8]})"
                for c in conflicts
            ]
            raise ValueError(
                f"Scheduling conflict: {len(conflicts)} agent(s) already "
                f"assigned to another mission on {mission_date}: "
                + ", ".join(conflict_names)
            )

        # Check max agents from system_rules
        max_agents_rule = await conn.fetchval("""
            SELECT rule_value FROM system_rules
            WHERE rule_code = 'FIELD_MISSION_MAX_AGENTS' AND is_active = true
        """)
        max_agents = int(max_agents_rule) if max_agents_rule else 20

        # Fresh count under the mission row lock (not the stale read).
        current_count = await conn.fetchval(
            "SELECT count(*) FROM field_mission_agents WHERE mission_id = $1",
            mission_id,
        )
        if current_count + len(agents) > max_agents:
            raise ValueError(
                f"Cannot assign {len(agents)} agents: would exceed max "
                f"of {max_agents} (currently {current_count})"
            )

        result = await MissionRepository.add_agents(conn, mission_id, agents)

        await _log_audit(
            conn, user_id, "mission.agents_assigned", "field_mission",
            str(mission_id), {
                "agent_ids": [str(a) for a in agent_ids],
                "count": len(agents),
            },
        )

        # Notify each assigned agent
        zone_names = await MissionService._resolve_zone_names(
            conn, mission.get("zone_ids"),
        )
        sup_info = await MissionService._get_supervisor_info(conn, user_id)
        for agent_data in agents:
            agent_row = await conn.fetchrow(
                "SELECT first_name, last_name, email, phone_number, preferred_language "
                "FROM users WHERE id = $1",
                agent_data["agent_id"],
            )
            if agent_row:
                EventBus.publish_nowait(EventType.MISSION_AGENT_ASSIGNED, {
                    "user_id": str(agent_data["agent_id"]),
                    "user_email": agent_row["email"],
                    "user_phone": agent_row["phone_number"],
                    "preferred_language": agent_row["preferred_language"] or "es",
                    "agent_name": f"{agent_row['first_name']} {agent_row['last_name']}".strip(),
                    "mission_id": str(mission_id),
                    "mission_date": str(mission["mission_date"]),
                    "mission_title": mission.get("title") or str(mission["mission_date"]),
                    "zone_names": zone_names,
                    "target_inspections": str(agent_data.get("target_inspections", 10)),
                    "supervisor_name": sup_info.get("supervisor_name", ""),
                })

        return result

    @staticmethod
    async def remove_agent(
        conn, user_id: UUID, mission_id: UUID, agent_id: UUID,
    ) -> bool:
        """Remove an agent from a planned mission."""
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        if not ctx["is_supervisor"]:
            raise ValueError("Only supervisors can remove agents")

        mission = await _scoped_mission(conn, ctx, mission_id, lock=True)

        # Can only remove from planned missions
        if mission["status"] != "planned":
            raise ValueError(
                f"Cannot remove agents from mission in status "
                f"'{mission['status']}'. Must be 'planned'."
            )

        success = await MissionRepository.remove_agent(
            conn, mission_id, agent_id,
        )

        if success:
            await _log_audit(
                conn, user_id, "mission.agent_removed", "field_mission",
                str(mission_id), {"removed_agent_id": str(agent_id)},
            )

        return success

    # ============================================================
    # AGENT STATUS
    # ============================================================

    VALID_AGENT_TRANSITIONS = {
        "assigned": {"active", "absent"},
        "active": {"absent", "completed"},
        "absent": {"assigned"},
        "completed": set(),
    }

    @staticmethod
    async def update_agent_status(
        conn, user_id: UUID, mission_id: UUID, agent_id: UUID,
        new_status: str, reason: Optional[str] = None,
    ) -> Dict:
        """Update an agent's status within a mission (supervisor only)."""
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        if not ctx["is_supervisor"]:
            raise ValueError("Only supervisors can update agent status")

        mission = await _scoped_mission(conn, ctx, mission_id, lock=True)

        if mission["status"] not in ("planned", "in_progress"):
            raise ValueError(
                f"Cannot update agents in mission status '{mission['status']}'"
            )

        # Fetch current agent status
        agent_row = await conn.fetchrow("""
            SELECT id, status, notes FROM field_mission_agents
            WHERE mission_id = $1 AND agent_id = $2
        """, mission_id, agent_id)

        if not agent_row:
            raise ValueError(f"Agent {agent_id} not found in mission {mission_id}")

        current = agent_row["status"]
        allowed = MissionService.VALID_AGENT_TRANSITIONS.get(current, set())
        if new_status not in allowed:
            raise ValueError(
                f"Invalid agent status transition: '{current}' -> '{new_status}'. "
                f"Allowed: {allowed or 'none'}"
            )

        updates = {"status": new_status}
        if new_status == "active":
            updates["started_at"] = datetime.now(timezone.utc)
        elif new_status == "absent" and reason:
            existing_notes = (agent_row["notes"] or "").strip()
            updates["notes"] = (
                f"{existing_notes}\n[Absent] {reason}".strip()
                if existing_notes
                else f"[Absent] {reason}"
            )[:2000]

        set_clauses = ", ".join(f"{k} = ${i+2}" for i, k in enumerate(updates.keys()))
        values = list(updates.values())
        await conn.execute(
            f"UPDATE field_mission_agents SET {set_clauses} "
            f"WHERE id = $1",
            agent_row["id"], *values,
        )

        await _log_audit(
            conn, user_id, "mission.agent_status_changed", "field_mission",
            str(mission_id), {
                "agent_id": str(agent_id),
                "from": current,
                "to": new_status,
                "reason": reason,
            },
        )

        return {"agent_id": str(agent_id), "status": new_status}

    # ============================================================
    # PLANNING HELPERS
    # ============================================================

    @staticmethod
    async def suggest_zones(conn, user_id: UUID, limit: int = 10) -> List[Dict]:
        """Priority zones of the supervisor's site, from the licences' risk
        score (M7: beneficiary-entity debt only, site jurisdiction, instalment
        and MED states, coverage — see field_planning_logic)."""
        from app.modules.inspections.services.field_planning_service import (
            FieldPlanningService,
        )
        from app.modules.inspections.services.field_planning_logic import zones_from_scored

        ctx = await InspectionService.resolve_inspector_context(conn, user_id)
        site = await FieldPlanningService.site(conn, ctx)
        scored = await FieldPlanningService.scored_licences(conn, site)
        zone_ids = sorted({s["zone_id"] for s in scored if s["zone_id"]})
        rows = await conn.fetch(
            "SELECT id, zone_code, name_es, zone_tier FROM commerce_zones WHERE id = ANY($1::uuid[])",
            zone_ids,
        )
        zones = {str(r["id"]): dict(r) for r in rows}
        return zones_from_scored(scored, zones, limit)

    @staticmethod
    async def get_agents_availability(
        conn, user_id: UUID, mission_date: date,
        entity_location_id: Optional[UUID] = None,
    ) -> List[Dict]:
        """Get agent availability for a specific date.

        If entity_location_id is provided, filters agents to that location
        (prevents cross-site assignment).
        """
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)
        return await MissionRepository.get_agents_availability(
            conn, ctx["entity_id"], mission_date,
            entity_location_id=scope_location_filter(ctx, entity_location_id),
        )

    # ============================================================
    # COMPLETE
    # ============================================================

    @staticmethod
    async def complete_mission(
        conn, user_id: UUID, mission_id: UUID,
        notes: Optional[str] = None,
        force: bool = False,
        force_reason: Optional[str] = None,
    ) -> Dict:
        """Complete a mission (supervisor only, must be in_progress).

        M2: inspections still in progress block the completion (409 with
        the list) unless the supervisor forces it with a reason (audited).
        Field cash not yet handed over blocks the completion (cash module
        E2), even when forced.
        """
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        if not ctx["is_supervisor"]:
            raise ValueError("Only supervisors can complete missions")

        mission = await _scoped_mission(conn, ctx, mission_id, lock=True)

        if mission["status"] != "in_progress":
            raise FieldConflictError("MISSION_NOT_IN_PROGRESS")

        open_insp = await open_inspections_for_mission(conn, mission_id)
        force_reason = (force_reason or "").strip()
        if open_insp:
            if not force:
                raise FieldConflictError(
                    "MISSION_OPEN_INSPECTIONS", extra={"open_inspections": open_insp},
                )
            if len(force_reason) < 10:
                raise FieldError("REASON_REQUIRED")
        # Cash module (E2): field cash not handed over blocks the completion,
        # forced or not (decision 2026-12-19: the cash must be remitted).
        pending_cash = await pending_field_cash_for_mission(conn, mission_id)
        if pending_cash:
            raise FieldConflictError(
                "MISSION_FIELD_CASH_UNREMITTED",
                extra={"pending_field_cash": pending_cash},
            )

        # Sync actual inspection counts before completing
        await MissionRepository.update_agent_actual_inspections(
            conn, mission_id,
        )

        # Append notes if provided
        if notes:
            existing_notes = (mission.get("notes") or "").strip()
            combined = (
                f"{existing_notes}\n[Completion] {notes}".strip()
                if existing_notes
                else f"[Completion] {notes}"
            )
            await MissionRepository.update(conn, mission_id, {
                "notes": combined[:2000],
            })

        completed = await MissionRepository.complete_mission(conn, mission_id)
        if not completed:
            raise FieldConflictError("MISSION_NOT_IN_PROGRESS")

        forced = bool(open_insp)
        if forced:
            await conn.execute(
                "UPDATE field_missions SET forced_completion_reason = $2 WHERE id = $1",
                mission_id, force_reason[:500],
            )

        await _log_audit(
            conn, user_id,
            "mission.completed_forced" if forced else "mission.completed",
            "field_mission", str(mission_id), {
                "agents_count": mission["agents_count"],
                "notes": notes,
                "forced_reason": force_reason if forced else None,
                "open_inspections": [i["inspection_id"] for i in open_insp],
                "pending_field_cash": len(pending_cash),
            },
        )

        # Compute summary stats for notification
        agents = await MissionRepository.get_mission_agents(conn, mission_id)
        actual_total = sum(a.get("actual_inspections", 0) for a in agents)
        target_total = sum(a.get("target_inspections", 10) for a in agents)

        stats = await conn.fetchrow("""
            SELECT
                COUNT(*) FILTER (WHERE result = 'conforme') AS conforme,
                COUNT(*) FILTER (WHERE result = 'non_conforme') AS non_conforme,
                COALESCE(SUM(payment_amount) FILTER (WHERE payment_collected), 0) AS collected,
                COUNT(*) FILTER (WHERE off_site) AS off_site
            FROM field_inspections
            WHERE mission_id = $1 AND status <> 'cancelled'
        """, mission_id)

        sup_info = await MissionService._get_supervisor_info(conn, user_id)
        zone_names = await MissionService._resolve_zone_names(
            conn, mission.get("zone_ids"),
        )

        # M7: the mission's planned companies (the closing trigger already
        # turned the unvisited ones into 'missed' — carried to next week).
        from app.modules.inspections.services.field_planning_service import (
            FieldPlanningService,
        )
        target_stats = await FieldPlanningService.target_counts(conn, mission_id)
        EventBus.publish_nowait(EventType.MISSION_COMPLETED, {
            "user_id": str(user_id),
            "user_email": sup_info.get("user_email"),
            "preferred_language": sup_info.get("preferred_language", "es"),
            "supervisor_name": sup_info.get("supervisor_name", ""),
            "mission_id": str(mission_id),
            "mission_date": str(mission["mission_date"]),
            "mission_title": mission.get("title") or str(mission["mission_date"]),
            "actual_inspections": str(actual_total),
            "target_inspections": str(target_total),
            "agent_count": str(len(agents)),
            "conforme_count": str(stats["conforme"] if stats else 0),
            "non_conforme_count": str(stats["non_conforme"] if stats else 0),
            "collected_amount": str(stats["collected"] if stats else 0),
            "completion_notes": notes or "",
            "zone_names": zone_names,
            "targets_visited": str(target_stats.get("visited", 0)),
            "targets_missed": str(target_stats.get("missed", 0)),
            # M6: off-site visits to review + link to the mission (report PDF)
            "off_site_count": str(stats["off_site"] if stats else 0),
        })

        completed = dict(completed)
        completed["warnings"] = {
            "pending_field_cash": pending_cash,
            "pending_field_cash_amount": sum(p["amount"] for p in pending_cash),
            "forced_with_open_inspections": [i["inspection_id"] for i in open_insp],
        }
        return completed

    # ============================================================
    # AGENT: MY MISSIONS (M2)
    # ============================================================

    @staticmethod
    async def list_my_missions(conn, user_id: UUID) -> List[Dict]:
        """Missions of the calling agent: today's and upcoming ones that are
        planned / in progress, plus in-progress ones from past days not yet
        closed. Each with the agent's own assignment, zones, the team and
        the progress (live counts, cancelled inspections excluded)."""
        rows = await conn.fetch("""
            SELECT fm.id, fm.title, fm.mission_date, fm.status, fm.notes,
                   fm.entity_location_id, el.location_name,
                   fm.zone_ids,
                   fma.status AS my_status, fma.assigned_zones,
                   fma.target_inspections AS my_target,
                   (SELECT count(*) FROM field_inspections fi
                    WHERE fi.mission_id = fm.id AND fi.agent_id = $1
                      AND fi.status <> 'cancelled') AS my_done,
                   (SELECT count(*) FROM field_inspections fi
                    WHERE fi.mission_id = fm.id AND fi.agent_id = $1
                      AND fi.status = 'in_progress') AS my_open,
                   (SELECT count(*) FROM field_inspections fi
                    WHERE fi.mission_id = fm.id AND fi.status <> 'cancelled') AS team_done,
                   (SELECT COALESCE(sum(a.target_inspections), 0)
                    FROM field_mission_agents a
                    WHERE a.mission_id = fm.id AND a.status <> 'absent') AS team_target,
                   (SELECT COALESCE(json_agg(json_build_object(
                        'agent_id', a.agent_id, 'name', u.full_name, 'status', a.status)
                        ORDER BY u.full_name), '[]'::json)
                    FROM field_mission_agents a JOIN users u ON u.id = a.agent_id
                    WHERE a.mission_id = fm.id) AS team,
                   su.full_name AS supervisor_name
            FROM field_mission_agents fma
            JOIN field_missions fm ON fm.id = fma.mission_id
            LEFT JOIN entity_locations el ON el.id = fm.entity_location_id
            LEFT JOIN users su ON su.id = fm.supervisor_id
            WHERE fma.agent_id = $1
              AND fma.status IN ('assigned', 'active')
              AND (
                  (fm.status IN ('planned', 'in_progress') AND fm.mission_date >= CURRENT_DATE)
                  OR fm.status = 'in_progress'
              )
            ORDER BY fm.mission_date, fm.created_at
            LIMIT 50
        """, user_id)

        zone_ids = {z for r in rows for z in (list(r["assigned_zones"] or []) + list(r["zone_ids"] or []))}
        zone_names: Dict[str, str] = {}
        if zone_ids:
            for z in await conn.fetch(
                "SELECT id, name_es AS name FROM commerce_zones WHERE id = ANY($1::uuid[])",
                list(zone_ids),
            ):
                zone_names[str(z["id"])] = z["name"]

        import json as _json
        today = date.today()
        out = []
        for r in rows:
            zones = [str(z) for z in (r["assigned_zones"] or r["zone_ids"] or [])]
            team = r["team"]
            if isinstance(team, str):
                team = _json.loads(team)
            out.append({
                "mission_id": str(r["id"]),
                "title": r["title"] or str(r["mission_date"]),
                "mission_date": str(r["mission_date"]),
                "is_today": r["mission_date"] == today,
                "status": r["status"],
                "notes": r["notes"],
                "site_name": r["location_name"],
                "supervisor_name": r["supervisor_name"],
                "my_status": r["my_status"],
                "zones": [{"id": z, "name": zone_names.get(z)} for z in zones],
                "my_target": int(r["my_target"] or 0),
                "my_done": int(r["my_done"] or 0),
                "my_open": int(r["my_open"] or 0),
                "team_done": int(r["team_done"] or 0),
                "team_target": int(r["team_target"] or 0),
                "team": [
                    {"agent_id": str(t["agent_id"]), "name": t["name"], "status": t["status"]}
                    for t in (team or [])
                ],
                # Usable for a new inspection: today's mission, open.
                "usable_today": (
                    r["mission_date"] == today
                    and r["status"] in ("planned", "in_progress")
                ),
            })
        return out

    MY_STATUS_TRANSITIONS = {
        "assigned": {"active"},
        "active": {"completed"},
    }

    @staticmethod
    async def update_my_status(
        conn, user_id: UUID, mission_id: UUID, new_status: str,
    ) -> Dict:
        """The agent starts (assigned → active) or ends (active → completed)
        their own participation. Starting opens a planned mission of today
        (planned → in_progress); ending is refused while one of the agent's
        inspections in this mission is still open."""
        row = await conn.fetchrow("""
            SELECT fma.id, fma.status, fm.status AS mission_status, fm.mission_date
            FROM field_mission_agents fma
            JOIN field_missions fm ON fm.id = fma.mission_id
            WHERE fma.mission_id = $1 AND fma.agent_id = $2
            FOR UPDATE OF fma, fm
        """, mission_id, user_id)
        if not row:
            raise FieldScopeError("MISSION_NOT_ASSIGNED")
        if row["mission_status"] not in ("planned", "in_progress"):
            raise FieldConflictError("MISSION_NOT_ACTIVE")
        if new_status not in MissionService.MY_STATUS_TRANSITIONS.get(row["status"], set()):
            raise FieldConflictError("AGENT_STATUS_TRANSITION")
        if new_status == "active" and row["mission_date"] != date.today():
            raise FieldConflictError("MISSION_NOT_ACTIVE")
        if new_status == "completed":
            open_count = await conn.fetchval("""
                SELECT count(*) FROM field_inspections
                WHERE mission_id = $1 AND agent_id = $2 AND status = 'in_progress'
            """, mission_id, user_id)
            if open_count:
                raise FieldConflictError("MISSION_OPEN_INSPECTIONS")

        if new_status == "active":
            await conn.execute("""
                UPDATE field_mission_agents
                SET status = 'active', started_at = COALESCE(started_at, NOW())
                WHERE id = $1
            """, row["id"])
            await conn.execute("""
                UPDATE field_missions
                SET status = 'in_progress', started_at = COALESCE(started_at, NOW()),
                    updated_at = NOW()
                WHERE id = $1 AND status = 'planned'
            """, mission_id)
        else:
            await MissionRepository.update_agent_actual_inspections(conn, mission_id)
            await conn.execute("""
                UPDATE field_mission_agents
                SET status = 'completed', completed_at = NOW()
                WHERE id = $1
            """, row["id"])

        await _log_audit(
            conn, user_id, "mission.agent_self_status", "field_mission",
            str(mission_id), {"from": row["status"], "to": new_status},
        )
        return {"mission_id": str(mission_id), "my_status": new_status}

    # ============================================================
    # STALE CLEANUP JOB (M2)
    # ============================================================

    @staticmethod
    async def run_stale_cleanup(conn, today: Optional[date] = None) -> Dict[str, int]:
        """Daily cleanup (caller holds the advisory lock; runs in one tx).

        1. Planned missions never started, 7+ days past → cancelled
           (unchanged behaviour).
        2. Inspections in progress for FIELD_INSPECTION_STALE_DAYS+ days:
           cancelled ('stale_auto') when nothing was collected and no notice
           or seal exists, otherwise flagged once to the supervisors.
        3. Missions in progress past mission_date + FIELD_MISSION_STALE_GRACE_DAYS:
           completed when no inspection is open and no field cash is
           pending, otherwise flagged once.
        Returns counts and the rows needing a notification.
        """
        today = today or date.today()
        stale_days = await _rule_int(conn, "FIELD_INSPECTION_STALE_DAYS", 2)
        grace = await _rule_int(conn, "FIELD_MISSION_STALE_GRACE_DAYS", 1)
        stats = {
            "missions_cancelled": 0, "inspections_cancelled": 0,
            "inspections_flagged": 0, "missions_completed": 0, "missions_flagged": 0,
        }
        notify: Dict[str, List[Dict]] = {
            "missions_cancelled": [], "inspections_flagged": [], "missions_flagged": [],
        }

        cancelled = await conn.fetch("""
            UPDATE field_missions fm
            SET status = 'cancelled', updated_at = NOW()
            FROM users u
            WHERE u.id = fm.supervisor_id
              AND fm.status = 'planned' AND fm.mission_date < $1
            RETURNING fm.id, fm.title, fm.mission_date, fm.supervisor_id,
                      u.email, u.first_name, u.last_name, u.preferred_language
        """, today - timedelta(days=7))
        stats["missions_cancelled"] = len(cancelled)
        notify["missions_cancelled"] = [dict(r) for r in cancelled]

        cutoff = today - timedelta(days=stale_days)
        auto = await conn.fetch("""
            UPDATE field_inspections fi
            SET status = 'cancelled', cancelled_at = NOW(),
                cancellation_reason = 'stale_auto', updated_at = NOW()
            WHERE fi.status = 'in_progress'
              AND fi.inspection_date < $1
              AND NOT COALESCE(fi.payment_collected, false)
              AND NOT COALESCE(fi.mise_en_demeure_issued, false)
              AND fi.seal_proposed_at IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM service_payments sp
                  WHERE sp.field_inspection_id = fi.id
                    AND sp.collection_type = 'field'
                    AND sp.workflow_status::text NOT IN (
                        'rejected_by_agent', 'expired',
                        'cancelled_by_user', 'cancelled_by_agent'))
            RETURNING fi.id, fi.mission_id
        """, cutoff)
        stats["inspections_cancelled"] = len(auto)
        for r in auto:
            await _log_audit(conn, None, "INSPECTION_CANCELLED", "field_inspection",
                             str(r["id"]), {"by": "cleanup_job", "reason": "stale_auto",
                                            "stale_days": stale_days})
        for mid in {r["mission_id"] for r in auto if r["mission_id"]}:
            await MissionRepository.update_agent_actual_inspections(conn, mid)

        flagged = await conn.fetch("""
            UPDATE field_inspections fi
            SET stale_flagged_at = NOW()
            FROM companies c, users u, entities e, entity_locations el
            WHERE fi.status = 'in_progress' AND fi.inspection_date < $1
              AND fi.stale_flagged_at IS NULL
              AND c.id = fi.company_id AND u.id = fi.agent_id
              AND e.id = fi.entity_id AND el.id = fi.entity_location_id
            RETURNING fi.id, fi.entity_id, fi.entity_location_id, fi.inspection_date,
                      c.legal_name AS company_name, u.full_name AS agent_name,
                      e.code AS entity_code, el.location_name
        """, cutoff)
        stats["inspections_flagged"] = len(flagged)
        notify["inspections_flagged"] = [dict(r) for r in flagged]

        overdue_missions = await conn.fetch("""
            SELECT fm.id FROM field_missions fm
            WHERE fm.status = 'in_progress' AND fm.mission_date < $1
            FOR UPDATE SKIP LOCKED
        """, today - timedelta(days=grace))
        for m in overdue_missions:
            mid = m["id"]
            has_open = await conn.fetchval(
                "SELECT 1 FROM field_inspections WHERE mission_id = $1 "
                "AND status = 'in_progress' LIMIT 1", mid,
            )
            has_cash = bool(await conn.fetch(_PENDING_FIELD_CASH_SQL, mid))
            if not has_open and not has_cash:
                await MissionRepository.update_agent_actual_inspections(conn, mid)
                done = await MissionRepository.complete_mission(conn, mid)
                if done:
                    stats["missions_completed"] += 1
                    await _log_audit(conn, None, "mission.completed", "field_mission",
                                     str(mid), {"by": "cleanup_job"})
                continue
            row = await conn.fetchrow("""
                UPDATE field_missions fm
                SET stale_flagged_at = NOW(), updated_at = NOW()
                FROM entities e, entity_locations el
                WHERE fm.id = $1 AND fm.stale_flagged_at IS NULL
                  AND e.id = fm.entity_id AND el.id = fm.entity_location_id
                RETURNING fm.id, fm.title, fm.mission_date, fm.entity_id,
                          fm.entity_location_id, e.code AS entity_code, el.location_name
            """, mid)
            if row:
                stats["missions_flagged"] += 1
                notify["missions_flagged"].append({
                    **dict(row), "open_inspections": bool(has_open),
                    "pending_field_cash": has_cash,
                })

        stats["_notify"] = notify  # type: ignore[assignment]
        return stats

    @staticmethod
    async def notify_stale(conn, notify: Dict[str, List[Dict]]) -> None:
        """E-mail the site supervisors (+ main office) about flagged work.
        Best effort, after the cleanup transaction committed."""
        rows = notify.get("inspections_flagged", []) + notify.get("missions_flagged", [])
        if not rows:
            return
        from html import escape
        from app.modules.inspections.services.field_sla_service import FieldSLAService

        recipients = await conn.fetch("""
            SELECT DISTINCT u.email, ap.entity_id, ap.entity_location_id,
                   COALESCE(el.is_main_office, false) AS main
            FROM agent_profiles ap
            JOIN users u ON u.id = ap.user_id
            JOIN entity_locations el ON el.id = ap.entity_location_id
            WHERE ap.entity_id = ANY($1::uuid[])
              AND ap.is_supervisor AND ap.is_active
              AND u.email IS NOT NULL AND u.status = 'active'
        """, list({r["entity_id"] for r in rows}))
        sla = FieldSLAService()
        for email in {x["email"] for x in recipients}:
            mine = [
                r for r in rows
                if any(x["email"] == email and x["entity_id"] == r["entity_id"]
                       and (x["main"] or x["entity_location_id"] == r["entity_location_id"])
                       for x in recipients)
            ]
            if not mine:
                continue
            body_rows = "".join(
                "<tr><td>{}</td><td>{} — {}</td><td>{}</td><td>{}</td></tr>".format(
                    escape(str(r.get("company_name") or r.get("title") or "-")),
                    escape(str(r["entity_code"])), escape(str(r["location_name"] or "-")),
                    escape(str(r.get("agent_name") or "-")),
                    escape(str(r.get("inspection_date") or r.get("mission_date"))),
                )
                for r in mine
            )
            html_body = sla._build_table_email(
                title="Trabajo de campo sin cerrar",
                subtitle=(
                    f"{len(mine)} inspección(es) o misión(es) siguen abiertas tras el "
                    f"plazo y no pudieron cerrarse automáticamente (cobro, "
                    f"requerimiento, precinto o efectivo pendiente)."
                ),
                color="#b45309",
                headers=["Empresa / misión", "Entidad — sede", "Agente", "Fecha"],
                rows_html=body_rows,
                action_text="Ciérrelas, anúlelas o regularice el efectivo desde el panel de supervisión.",
            )
            await sla._send_email_async(
                email, f"[CAMPO] {len(mine)} trabajo(s) sin cerrar", html_body,
            )
