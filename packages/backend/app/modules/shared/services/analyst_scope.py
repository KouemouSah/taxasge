"""
Server-side scope of the AI analyst tools (phase B — 2026-12-17).

Every analyst tool used to rebuild its own filter from loose kwargs
(`_entity_code`, `_is_main_office`, `_entity_location_id`) and treated a
missing value as "no filter": an empty entity code meant the GLOBAL view, a
reference was matched with ILIKE across every entity, and some tools fell back
to an `entity_code` argument proposed by the model.

`AnalystScope` replaces that with one object, built once per request from the
caller's active agent profile and injected by the server as `_scope`:

- `users.role = 'admin'`             → unrestricted (`is_admin`)
- any other caller                   → own entity + its active child entities
- profile on a satellite site        → that site only
- no active profile / entity / site   → no scope at all (the route answers 404)

Tools call `scope_of(kwargs)`; a missing scope raises `ScopeDenied`, so a tool
reached without the server-side context returns an error instead of global
data (fail closed). Every predicate is an exact, parameterised match.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import asyncpg


class ScopeDenied(Exception):
    """Raised when a tool runs without a server-built scope or out of it."""


Clause = Tuple[str, List[Any]]


@dataclass(frozen=True)
class AnalystScope:
    user_id: str
    is_admin: bool
    entity_codes: Tuple[str, ...] = field(default_factory=tuple)
    # Satellite site of the caller; None = every site of the scoped entities.
    location_id: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.is_admin and not self.entity_codes:
            raise ScopeDenied("empty analyst scope")

    # ── SQL fragments (each returns (" AND …", params)) ──────────────────
    def entity_clause(self, column: str, offset: int) -> Clause:
        """`column` (an entity code column) restricted to the scope."""
        if self.is_admin:
            return "", []
        return f" AND {column} = ANY(${offset + 1}::text[])", [list(self.entity_codes)]

    def site_clause(self, column: str, offset: int) -> Clause:
        """`column` (an entity_location_id column) restricted to the caller's site."""
        if self.is_admin or not self.location_id:
            return "", []
        return f" AND {column} = ${offset + 1}::uuid", [self.location_id]

    def request_clause(self, alias: str, offset: int) -> Clause:
        """service_requests row (alias) inside the scope: entity + site."""
        e_sql, e_params = self.entity_clause(f"{alias}.entity_code", offset)
        s_sql, s_params = self.site_clause(f"{alias}.entity_location_id", offset + len(e_params))
        return e_sql + s_sql, e_params + s_params

    def payment_clause(self, alias: str, offset: int) -> Clause:
        """service_payments row (alias) inside the scope.

        `service_payments.entity_code` is the COLLECTING entity (TESORO,
        AYUNTAMIENTO, …). The site of a payment is the site of the agent who
        validated it (`validated_by_agent_id` → agent_profiles.id).
        """
        e_sql, e_params = self.entity_clause(f"{alias}.entity_code", offset)
        if self.is_admin or not self.location_id:
            return e_sql, e_params
        n = offset + len(e_params) + 1
        s_sql = (
            f" AND {alias}.validated_by_agent_id IN ("
            f"SELECT ap_site.id FROM agent_profiles ap_site "
            f"WHERE ap_site.entity_location_id = ${n}::uuid)"
        )
        return e_sql + s_sql, e_params + [self.location_id]

    def agent_clause(self, alias: str, offset: int) -> Clause:
        """agent_profiles row (alias) inside the scope: entity + site."""
        if self.is_admin:
            return "", []
        e_sql = (
            f" AND {alias}.entity_id IN ("
            f"SELECT e_sc.id FROM entities e_sc WHERE e_sc.code = ANY(${offset + 1}::text[]))"
        )
        params: List[Any] = [list(self.entity_codes)]
        s_sql, s_params = self.site_clause(f"{alias}.entity_location_id", offset + 1)
        return e_sql + s_sql, params + s_params

    def allows_entity(self, code: Optional[str]) -> bool:
        return self.is_admin or (isinstance(code, str) and code in self.entity_codes)

    @property
    def cache_key(self) -> str:
        """Stable cache key component: two callers share an answer only when
        their scope is identical."""
        if self.is_admin:
            return "admin"
        return f"{','.join(sorted(self.entity_codes))}@{self.location_id or 'all'}"


def scope_of(kwargs: Dict[str, Any]) -> AnalystScope:
    """The server-injected scope of a tool call, or ScopeDenied (fail closed)."""
    scope = kwargs.get("_scope")
    if not isinstance(scope, AnalystScope):
        raise ScopeDenied("analyst tool called without a server-side scope")
    return scope


_PROFILE_QUERY = """
    SELECT e.code AS entity_code, ap.entity_location_id,
           COALESCE(el.is_main_office, false) AS is_main_office,
           COALESCE((
               SELECT array_agg(c.code ORDER BY c.code)
               FROM entities c
               WHERE c.parent_entity_id = e.id AND c.is_active = true
           ), '{}') AS child_codes
    FROM agent_profiles ap
    JOIN entities e ON e.id = ap.entity_id AND e.is_active = true
    LEFT JOIN entity_locations el ON el.id = ap.entity_location_id
    WHERE ap.user_id = $1::uuid AND ap.is_active = true
    LIMIT 1
"""


async def resolve_analyst_scope(
    db: asyncpg.Connection, user_id: str, role: Optional[str]
) -> Optional[AnalystScope]:
    """Scope of the caller, or None when they have none (no active profile).

    Only `users.role = 'admin'` gets the unrestricted scope — holding an
    admin-ish permission (agent.view, treasury.view_all…) is not enough.
    A profile on the main office covers every site of its entities; a profile
    without a site has no scope (fail closed — every active profile has one).
    """
    if role == "admin":
        return AnalystScope(user_id=str(user_id), is_admin=True)
    row = await db.fetchrow(_PROFILE_QUERY, str(user_id))
    if not row or not row["entity_code"] or not row["entity_location_id"]:
        return None
    codes: Sequence[str] = [row["entity_code"], *(row["child_codes"] or [])]
    location = None if row["is_main_office"] else str(row["entity_location_id"])
    return AnalystScope(
        user_id=str(user_id),
        is_admin=False,
        entity_codes=tuple(dict.fromkeys(codes)),
        location_id=location,
    )


async def scope_workflow_codes(db: asyncpg.Connection, scope: AnalystScope) -> Optional[frozenset]:
    """Workflow codes of the scoped entities, read from the DB (never from the
    model or from client-side context). None = every workflow (admin)."""
    if scope.is_admin:
        return None
    rows = await db.fetch(
        """
        SELECT DISTINCT wf
        FROM entities e,
             jsonb_array_elements_text(
                 CASE WHEN jsonb_typeof(e.workflow_codes) = 'array'
                      THEN e.workflow_codes ELSE '[]'::jsonb END) AS wf
        WHERE e.code = ANY($1::text[]) AND e.is_active = true
        """,
        list(scope.entity_codes),
    )
    return frozenset(r["wf"] for r in rows)


async def require_workflow(db: asyncpg.Connection, scope: AnalystScope, workflow_code: Any) -> str:
    """The workflow code if it belongs to the scope, else ScopeDenied."""
    if not isinstance(workflow_code, str) or not workflow_code:
        raise ScopeDenied("workflow_code required")
    allowed = await scope_workflow_codes(db, scope)
    if allowed is not None and workflow_code not in allowed:
        raise ScopeDenied(f"workflow {workflow_code!r} outside scope")
    return workflow_code
