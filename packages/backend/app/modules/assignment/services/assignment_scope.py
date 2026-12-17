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
from uuid import UUID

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


async def item_in_scope(db, scope, item_id) -> bool:
    """Resolve the item by its id in every table assignments point to and
    check it against the scope. The declared item_type is free text
    (declaration type, workflow code, ...) so it is NOT trusted: an id that
    resolves nowhere is refused (fail closed).

    - service_requests  → entity or workflow in scope
    - service_payments  → payment entity in scope
    - license_obligations → obligation ministry is the ministry of an entity
      in scope (holds for every existing obligation assignment, 2026-12-17)
    """
    key = str(item_id)
    row = await db.fetchrow(
        "SELECT entity_code, workflow_code FROM service_requests WHERE id = $1::uuid", key
    )
    if row:
        return scope.allows_request(row["entity_code"], row["workflow_code"])
    row = await db.fetchrow("SELECT entity_code FROM service_payments WHERE id = $1::uuid", key)
    if row:
        return scope.allows_entity(row["entity_code"])
    ministry_id = await db.fetchval("SELECT ministry_id FROM license_obligations WHERE id = $1::uuid", key)
    if ministry_id is not None:
        return bool(await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM entities WHERE ministry_id = $1 AND code = ANY($2::text[]))",
            ministry_id, sorted(scope.entity_codes),
        ))
    return False


async def require_new_assignment_scope(db, current_user, agent_profile_id, item_type, item_id) -> None:
    """Manual assignment: the target agent AND the item must be in scope."""
    scope = await resolve_agent_scope(db, current_user)
    if scope.is_admin:
        return
    if not scope.allows_entity(await agent_profile_entity(db, agent_profile_id)):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Target agent outside your scope")
    try:
        UUID(str(item_id))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
    if not await item_in_scope(db, scope, item_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Item not found")
