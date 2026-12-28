"""In-app notifications for agents and supervisors (P8-6c, migration 370).

Producers are the request transitions (request_transitions.py): each notice
is written on the transition's connection, inside its transaction, so a
rolled-back transition leaves no notice and a committed one always has its
notices. Rows carry display data only (reference, workflow, decision, actor
name); the client renders the text in its own locale from ``kind``.

Who is told what:

- escalation_created  -> every supervisor who can handle the escalation:
  active supervisor profile, the request in their scope (app/core/agent_scope:
  own entity, child entities, the ministry's entities for a ministry agent,
  by entity or by workflow), their forced site respected (site supervisor,
  city-scoped entity, the supervisor routes' rule) and the queue.view
  permission of the escalation list. Not the escalator, not admin accounts
  (unrestricted scope: they would receive every escalation of the country).
- request_assigned    -> the agent a request was deliberately given to
  (reassign, takeover by someone else, rebalance, escalation assigned or
  handed back). Automatic dispatch is not notified: the new file is in the
  agent's queue, and one row per dispatched request would only grow the table.
- escalation_decided  -> the agents who escalated (four-eyes set), when a
  supervisor approves, rejects or assigns the escalated request.
- escalation_expired  -> the agent who escalated, when the SLA expired.
"""

import json
from typing import Any, Dict, Iterable, List, Optional
from uuid import UUID

import asyncpg

KINDS = ("escalation_created", "request_assigned", "escalation_decided", "escalation_expired")
ESCALATION_LIST_PERMISSION = "queue.view"
READ_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 90

_CITY_SCOPED_ENTITIES = ("AYUNTAMIENTO", "CAMARA_COMERCIO")

# Inverse of the supervision scope: the supervisors whose scope (agent_scope's
# _SCOPE_QUERY) covers the request and whose forced site
# (supervisor_routes._get_effective_location_id) is the request's site.
# tests/integration/db/test_staff_notifications_p86c.py compares it with
# resolve_supervision on the seeded entity tree.
_ESCALATION_CANDIDATES = """
    SELECT DISTINCT ap.user_id
    FROM agent_profiles ap
    JOIN users u ON u.id = ap.user_id
    LEFT JOIN entities own ON own.id = ap.entity_id
    LEFT JOIN entity_locations el ON el.id = ap.entity_location_id
    WHERE ap.is_active = true AND ap.is_supervisor = true
      AND u.status = 'active' AND u.role::text <> 'admin'
      AND ap.user_id IS DISTINCT FROM $4::uuid
      AND EXISTS (
          SELECT 1 FROM entities x
          WHERE x.is_active = true
            AND (x.id = ap.entity_id
                 OR x.parent_entity_id = ap.entity_id
                 OR (ap.agent_type = 'ministry_agent'
                     AND COALESCE(own.ministry_id, ap.ministry_id) IS NOT NULL
                     AND x.ministry_id = COALESCE(own.ministry_id, ap.ministry_id)))
            AND (x.code = $1::text
                 OR (jsonb_typeof(x.workflow_codes) = 'array' AND x.workflow_codes ? $2::text))
      )
      AND CASE
            WHEN own.code = ANY($5::text[]) THEN
                ap.entity_location_id IS NOT NULL AND ap.entity_location_id = $3::uuid
            WHEN ap.entity_location_id IS NOT NULL AND NOT COALESCE(el.is_main_office, false) THEN
                ap.entity_location_id = $3::uuid
            ELSE true
          END IS TRUE
"""


async def escalation_recipients(conn: asyncpg.Connection, *, entity_code: Optional[str],
                                workflow_code: Optional[str], location_id: Optional[UUID],
                                escalated_by: Optional[UUID]) -> List[UUID]:
    """Supervisors to tell about a new escalation (see the module docstring)."""
    from app.modules.permissions.repositories.user_permission_repository import UserPermissionRepository

    rows = await conn.fetch(_ESCALATION_CANDIDATES, entity_code, workflow_code, location_id,
                            escalated_by, list(_CITY_SCOPED_ENTITIES))
    perms = UserPermissionRepository(conn)
    out = []
    for r in rows:
        if await perms.has_permission(str(r["user_id"]), ESCALATION_LIST_PERMISSION):
            out.append(r["user_id"])
    return out


async def notify(conn: asyncpg.Connection, user_ids: Iterable[Optional[UUID]], kind: str, *,
                 request_id: Optional[UUID], payload: Optional[Dict[str, Any]] = None,
                 exclude: Iterable[Optional[UUID]] = ()) -> int:
    """One row per distinct recipient, in one statement. Returns the count."""
    if kind not in KINDS:
        raise ValueError(f"Unknown staff notification kind '{kind}'")
    skip = {str(u) for u in exclude if u}
    recipients = sorted({str(u) for u in user_ids if u and str(u) not in skip})
    if not recipients:
        return 0
    await conn.execute(
        """
        INSERT INTO staff_notifications (user_id, kind, service_request_id, payload)
        SELECT r, $2, $3, $4::jsonb FROM unnest($1::uuid[]) AS r
        """,
        recipients, kind, request_id, json.dumps(payload or {}),
    )
    return len(recipients)


async def user_name(conn: asyncpg.Connection, user_id: Optional[UUID]) -> Optional[str]:
    if not user_id:
        return None
    return await conn.fetchval(
        "SELECT COALESCE(full_name, NULLIF(TRIM(COALESCE(first_name, '') || ' ' || COALESCE(last_name, '')), ''))"
        " FROM users WHERE id = $1::uuid",
        str(user_id),
    )


# ── reads (the caller's own rows only) ───────────────────────────────────────

async def list_for_user(conn: asyncpg.Connection, user_id: UUID, *, unread_only: bool,
                        limit: int, offset: int) -> Dict[str, Any]:
    rows = await conn.fetch(
        """
        SELECT n.id, n.kind, n.service_request_id, n.payload, n.created_at, n.read_at,
               COUNT(*) OVER () AS total
        FROM staff_notifications n
        WHERE n.user_id = $1::uuid AND ($2::boolean IS FALSE OR n.read_at IS NULL)
        ORDER BY n.created_at DESC, n.id
        LIMIT $3 OFFSET $4
        """,
        str(user_id), unread_only, limit, offset,
    )
    unread = await unread_count(conn, user_id)
    total = rows[0]["total"] if rows else (
        await conn.fetchval(
            "SELECT COUNT(*) FROM staff_notifications WHERE user_id = $1::uuid"
            " AND ($2::boolean IS FALSE OR read_at IS NULL)",
            str(user_id), unread_only,
        ) if offset else 0
    )
    items = []
    for r in rows:
        payload = r["payload"]
        if isinstance(payload, str):
            payload = json.loads(payload)
        items.append({
            "id": r["id"], "kind": r["kind"], "service_request_id": r["service_request_id"],
            "payload": payload or {}, "created_at": r["created_at"], "read_at": r["read_at"],
        })
    return {"items": items, "total": int(total or 0), "unread": unread}


async def unread_count(conn: asyncpg.Connection, user_id: UUID) -> int:
    return int(await conn.fetchval(
        "SELECT COUNT(*) FROM staff_notifications WHERE user_id = $1::uuid AND read_at IS NULL",
        str(user_id),
    ) or 0)


async def mark_read(conn: asyncpg.Connection, user_id: UUID, notification_id: UUID) -> bool:
    """False when the notice does not exist or belongs to someone else."""
    row = await conn.fetchrow(
        """
        UPDATE staff_notifications SET read_at = COALESCE(read_at, NOW())
        WHERE id = $1::uuid AND user_id = $2::uuid
        RETURNING id
        """,
        str(notification_id), str(user_id),
    )
    return row is not None


async def mark_all_read(conn: asyncpg.Connection, user_id: UUID) -> int:
    status = await conn.execute(
        "UPDATE staff_notifications SET read_at = NOW() WHERE user_id = $1::uuid AND read_at IS NULL",
        str(user_id),
    )
    return int(status.split()[-1]) if status else 0


async def purge(conn: asyncpg.Connection) -> int:
    """Retention: read rows after READ_RETENTION_DAYS, any row after MAX_RETENTION_DAYS."""
    status = await conn.execute(
        """
        DELETE FROM staff_notifications
        WHERE (read_at IS NOT NULL AND read_at < NOW() - make_interval(days => $1))
           OR created_at < NOW() - make_interval(days => $2)
        """,
        READ_RETENTION_DAYS, MAX_RETENTION_DAYS,
    )
    return int(status.split()[-1]) if status else 0
