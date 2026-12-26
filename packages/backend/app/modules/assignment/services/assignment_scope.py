"""
Entity scope for assignments (BOLA 4b-2 — 2026-12-17).

Every supervisor is auto-granted the assignment.* permissions
(PermissionService generic prefixes), so the permission alone let a
supervisor of one entity read, cancel, reassign or re-prioritise the
assignments of any other entity. Assignments cover several item types
(service_request, payment_validation, obligation_processing); the common,
item-type-independent anchor is the entity of the ASSIGNED AGENT, which must
be in the caller's scope (app/core/agent_scope.py).
"""

from typing import Iterable, Optional

from fastapi import HTTPException, status

from app.core.agent_scope import resolve_agent_scope


async def agent_profile_entity(db, agent_profile_id) -> Optional[str]:
    return await db.fetchval(
        """
        SELECT e.code FROM agent_profiles ap
        LEFT JOIN entities e ON e.id = ap.entity_id
        WHERE ap.id = $1::uuid
        """,
        str(agent_profile_id),
    )


async def require_assignment_scope(db, current_user, assignment_ids: Iterable, new_agent_profile_id=None) -> None:
    """404 if any assignment's agent is outside the caller's entity scope;
    403 if the reassignment target agent is."""
    scope = await resolve_agent_scope(db, current_user)
    if scope.is_admin:
        return
    ids = [str(a) for a in assignment_ids]
    rows = await db.fetch(
        """
        SELECT a.id, e.code AS entity_code
        FROM assignments a
        JOIN agent_profiles ap ON ap.id = a.agent_profile_id
        LEFT JOIN entities e ON e.id = ap.entity_id
        WHERE a.id = ANY($1::uuid[])
        """,
        ids,
    )
    in_scope = {str(r["id"]) for r in rows if scope.allows_entity(r["entity_code"])}
    if any(i not in in_scope for i in ids):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Assignment not found")
    if new_agent_profile_id is not None:
        if not scope.allows_entity(await agent_profile_entity(db, new_agent_profile_id)):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Target agent outside your scope")
