"""Notifications of the weekly control plan (M7 / M4).

Always called AFTER the transaction that created the drafts / missions
committed (a rolled-back approval must notify nobody).
"""

import logging
from typing import Dict
from uuid import UUID

from app.core.events.event_bus import EventBus
from app.core.events.event_types import EventType

logger = logging.getLogger(__name__)


async def _user(conn, user_id) -> Dict:
    row = await conn.fetchrow("""
        SELECT id, email, phone_number, full_name, COALESCE(preferred_language, 'es') AS lang
        FROM users WHERE id = $1
    """, UUID(str(user_id)))
    return dict(row) if row else {}


async def notify_plan_approved(conn, notify: Dict) -> int:
    """Each agent: MISSION_AGENT_ASSIGNED per planned day; the approving
    supervisor: FIELD_PLAN_APPROVED. Returns the number of events."""
    sent = 0
    sup = await _user(conn, notify["supervisor_id"])
    for a in notify.get("agents", []):
        u = await _user(conn, a["agent_id"])
        if not u:
            continue
        EventBus.publish_nowait(EventType.MISSION_AGENT_ASSIGNED, {
            "user_id": str(u["id"]),
            "user_email": u["email"],
            "user_phone": u["phone_number"],
            "preferred_language": u["lang"],
            "agent_name": u["full_name"],
            "mission_id": a["mission_id"],
            "mission_date": a["mission_date"],
            "mission_title": a["mission_title"],
            "zone_names": "",
            "target_inspections": str(a["targets"]),
            "supervisor_name": sup.get("full_name", ""),
        })
        sent += 1
    if sup:
        EventBus.publish_nowait(EventType.FIELD_PLAN_APPROVED, {
            "user_id": str(sup["id"]),
            "user_email": sup["email"],
            "preferred_language": sup["lang"],
            "supervisor_name": sup["full_name"],
            "site_name": notify.get("site_name") or "",
            "week_start": notify["week_start"],
            "missions_count": str(notify["missions_count"]),
            "targets_count": str(notify["targets_count"]),
            "agents_count": str(notify["agents_count"]),
        })
        sent += 1
    return sent


async def notify_drafts_ready(conn, drafts) -> int:
    """FIELD_PLAN_DRAFT_READY to the supervisors of each site."""
    from app.modules.inspections.services.field_planning_service import FieldPlanningService
    sent = 0
    for d in drafts:
        for sup in await FieldPlanningService.site_supervisors(conn, UUID(d["location_id"])):
            EventBus.publish_nowait(EventType.FIELD_PLAN_DRAFT_READY, {
                "user_id": str(sup["id"]),
                "user_email": sup["email"],
                "preferred_language": sup["lang"],
                "supervisor_name": sup["full_name"],
                "site_name": d.get("site_name") or "",
                "week_start": d["week_start"],
                "draft_id": d["draft_id"],
                "targets_count": str(d.get("targets_count", 0)),
                "agents_count": str(d.get("agents_count", 0)),
                "carried_count": str(d.get("carried_count", 0)),
            })
            sent += 1
    return sent
