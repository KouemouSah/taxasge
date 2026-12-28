"""
Server-side entity scope for agents (BOLA guard, phase 4b — 2026-12-17).

Permissions say WHAT an agent may do; this module says ON WHICH ENTITIES.
Before it, routes took `entity_code` from the path/query and request ids from
the URL without ever comparing them with the caller's own entity: an agent of
DGT could list CNEDOGE_PASAPORTE requests and open citizens' identity documents.

The scope mirrors exactly what the agent dashboard already shows
(agent_profile_repository.get_profile → child_entity_codes / ministry_entities,
web useEntityAccess):

- entity agent   → own entity + its active child entities
- ministry agent → every active entity of the ministry
- users.role = 'admin' → unrestricted (same rule as PermissionService)
- no active agent profile → empty scope (fail closed)

A request is in scope when its entity OR its workflow belongs to the scope —
the same rule the entity list uses (sr.workflow_code = ANY(entity workflows)),
so shared workflows such as BUNDLE_PAYMENT keep working for ministries.

Out-of-scope request ids answer 404 (not 403) so ids cannot be probed.
Codes are matched exactly (see _exact).
"""

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Dict, FrozenSet, Optional
from uuid import UUID

import asyncpg
from fastapi import Depends, HTTPException, status

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.users.models.user import UserResponse


_SCOPE_QUERY = """
    WITH me AS (
        SELECT ap.entity_id, ap.agent_type,
               COALESCE(e.ministry_id, ap.ministry_id) AS ministry_id
        FROM agent_profiles ap
        LEFT JOIN entities e ON e.id = ap.entity_id
        WHERE ap.user_id = $1 AND ap.is_active = true
        LIMIT 1
    ), scoped AS (
        SELECT x.code, x.workflow_codes
        FROM entities x, me
        WHERE x.is_active = true
          AND (
                x.id = me.entity_id
             OR x.parent_entity_id = me.entity_id
             OR (me.agent_type = 'ministry_agent' AND me.ministry_id IS NOT NULL
                 AND x.ministry_id = me.ministry_id)
          )
    )
    SELECT
        COALESCE((SELECT array_agg(DISTINCT code) FROM scoped), '{}') AS entity_codes,
        COALESCE((
            SELECT array_agg(DISTINCT wf)
            FROM scoped, jsonb_array_elements_text(
                CASE WHEN jsonb_typeof(scoped.workflow_codes) = 'array'
                     THEN scoped.workflow_codes ELSE '[]'::jsonb END) AS wf
        ), '{}') AS workflow_codes
"""


# Filter values that match no row: a caller held to an entity / a site who
# has none sees nothing (fail closed) instead of falling back to "no filter".
NO_SITE = "00000000-0000-0000-0000-000000000000"  # no entity_locations row has this id
NO_ENTITY = "#none"  # entity codes are [A-Z0-9_]


def _exact(code: Optional[str]) -> Optional[str]:
    """Codes are compared EXACTLY as stored in `entities` (no case folding,
    no trimming): the value checked here is the value the route then queries
    with, so a variant such as 'dgt ' can never pass the check and select
    something else (or nothing, and drop a filter) further down."""
    return code if isinstance(code, str) and code else None


@dataclass(frozen=True)
class AgentScope:
    user_id: UUID
    is_admin: bool
    entity_codes: FrozenSet[str]
    workflow_codes: FrozenSet[str]

    # ── predicates ────────────────────────────────────────────────
    def allows_entity(self, entity_code: Optional[str]) -> bool:
        if self.is_admin:
            return True
        code = _exact(entity_code)
        return code is not None and code in self.entity_codes

    def allows_workflow(self, workflow_code: Optional[str]) -> bool:
        if self.is_admin:
            return True
        code = _exact(workflow_code)
        return code is not None and code in self.workflow_codes

    def allows_request(self, entity_code: Optional[str], workflow_code: Optional[str]) -> bool:
        return self.allows_entity(entity_code) or self.allows_workflow(workflow_code)

    # ── guards ────────────────────────────────────────────────────
    def require_entity(self, entity_code: Optional[str]) -> None:
        """403 when an explicitly requested entity is outside the caller's scope."""
        if not self.allows_entity(entity_code):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Entity outside your scope",
            )

    def require_workflow(self, workflow_code: Optional[str]) -> None:
        if not self.allows_workflow(workflow_code):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Workflow outside your scope",
            )

    def require_entity_or_default(self, entity_code: Optional[str]) -> Optional[str]:
        """For routes where entity_code is optional and None meant 'every entity'.

        Admin keeps the global view (None). Anyone else must name an entity of
        their scope; when they have exactly one, it is used by default.
        """
        if self.is_admin:
            return entity_code
        if entity_code:
            self.require_entity(entity_code)
            return entity_code
        if len(self.entity_codes) == 1:
            return next(iter(self.entity_codes))
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="entity_code is required",
        )

    async def require_request(self, db: asyncpg.Connection, request_id) -> None:
        """404 unless the service request exists and is in scope."""
        await self.require_request_of(
            db,
            "SELECT entity_code, workflow_code FROM service_requests WHERE id = $1::uuid",
            request_id,
            not_found="Service request not found",
        )

    async def require_request_of(self, db: asyncpg.Connection, sql: str, object_id, not_found: str) -> None:
        """404 unless `sql` (one $1 param) resolves `object_id` to an in-scope request.

        `sql` must return entity_code and workflow_code columns of the owning
        service request (e.g. a document or reservation joined to it).
        """
        try:
            key = str(UUID(str(object_id)))
        except (ValueError, TypeError):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found)
        row = await db.fetchrow(sql, key)
        if not row or not self.allows_request(row["entity_code"], row["workflow_code"]):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=not_found)


async def resolve_agent_scope(db: asyncpg.Connection, user: UserResponse) -> AgentScope:
    role = user.role.value if hasattr(user.role, "value") else str(user.role)
    if role == "admin":
        return AgentScope(user.id, True, frozenset(), frozenset())
    row = await db.fetchrow(_SCOPE_QUERY, user.id)
    return AgentScope(
        user_id=user.id,
        is_admin=False,
        entity_codes=frozenset(_exact(c) for c in (row["entity_codes"] or []) if c),
        workflow_codes=frozenset(_exact(w) for w in (row["workflow_codes"] or []) if w),
    )


async def resolve_agent_scope_by_user_id(db: asyncpg.Connection, user_id) -> AgentScope:
    """Same as resolve_agent_scope when only the user id is at hand."""
    role = await db.fetchval("SELECT role::text FROM users WHERE id = $1::uuid", str(user_id))
    return await resolve_agent_scope(db, SimpleNamespace(id=user_id, role=role or ""))


async def agent_handles(db: asyncpg.Connection, request_row, agent_location_id, agent_user_id,
                        scopes: Optional[Dict[Any, "AgentScope"]] = None) -> bool:
    """Whether an agent may hold a request (row with entity_code, workflow_code,
    entity_location_id): an agent bound to another site cannot take the file
    of this site, and the agent's own scope must cover it (assigned a file
    outside it, they could not open it). ``scopes`` caches the scopes of a
    batch (rebalance, eligible agents) by user id."""
    if (request_row["entity_location_id"] is not None and agent_location_id is not None
            and agent_location_id != request_row["entity_location_id"]):
        return False
    scope = scopes.get(agent_user_id) if scopes is not None else None
    if scope is None:
        scope = await resolve_agent_scope_by_user_id(db, agent_user_id)
        if scopes is not None:
            scopes[agent_user_id] = scope
    return scope.allows_request(request_row["entity_code"], request_row["workflow_code"])


async def get_agent_scope(
    current_user: UserResponse = Depends(get_current_user),
    db: asyncpg.Connection = Depends(get_database),
) -> AgentScope:
    """FastAPI dependency — one SQL query, cached by FastAPI for the request."""
    return await resolve_agent_scope(db, current_user)
