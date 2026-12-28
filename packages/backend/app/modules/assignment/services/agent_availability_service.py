# -*- coding: utf-8 -*-
"""Agent availability sweep (P8-5c).

Run by the internal scheduler, one instance at a time (the caller holds a
session advisory lock):

1. an absence whose ``unavailable_until`` has passed ends: the agent is
   available again and receives work from the next dispatch;
2. safety net: a deactivated or unavailable agent who still holds service
   requests (changed outside the API, or a release interrupted) has them
   sent back to dispatch through ``request_transitions.release_agent_work``.
"""

from typing import Dict
from uuid import UUID

import asyncpg
from loguru import logger

from app.modules.service_requests.services import request_transitions as transitions

# Agents whose work is released per run (each costs one transaction per file)
RELEASE_BATCH = 50


async def restore_ended_absences(db: asyncpg.Connection) -> int:
    rows = await db.fetch(
        """
        UPDATE agent_workloads
        SET availability = 'available', availability_reason = NULL, unavailable_until = NULL
        WHERE availability <> 'available' AND unavailable_until IS NOT NULL AND unavailable_until <= NOW()
        RETURNING agent_profile_id
        """
    )
    for row in rows:
        logger.info(f"Absence ended: agent_profile {row['agent_profile_id']} available again")
    return len(rows)


async def release_absent_agents_work(db: asyncpg.Connection) -> Dict[str, int]:
    """Agents unavailable or deactivated who still hold a non-escalated
    service request (escalations they hold wait for a supervisor)."""
    agents = await db.fetch(
        """
        SELECT DISTINCT a.agent_profile_id,
               CASE WHEN NOT ap.is_active THEN 'deactivated'
                    ELSE 'unavailable (' || aw.availability::text || ')' END AS reason
        FROM assignments a
        JOIN agent_profiles ap ON ap.id = a.agent_profile_id
        LEFT JOIN agent_workloads aw ON aw.agent_profile_id = ap.id
        JOIN service_requests sr ON sr.id = a.item_id
        WHERE a.item_type = 'service_request'
          AND a.status IN ('assigned', 'in_progress', 'pending_review')
          AND NOT COALESCE(sr.escalated, false)
          AND (NOT ap.is_active OR COALESCE(aw.availability::text, 'available') <> 'available')
        LIMIT $1
        """,
        RELEASE_BATCH,
    )
    released = 0
    for agent in agents:
        work = await transitions.release_agent_work(
            db, UUID(str(agent["agent_profile_id"])), actor_user_id=None, reason=agent["reason"])
        released += len(work.released)
    return {"agents": len(agents), "released": released}


async def run_availability_sweep(db: asyncpg.Connection) -> Dict[str, int]:
    restored = await restore_ended_absences(db)
    swept = await release_absent_agents_work(db)
    return {"restored": restored, **swept}
