"""
Shared counter queue for manual (cash / check) payments — phase D, migration 345.

Before: each manual payment was pushed to ONE named agent at creation; the
citizen walks into the counter of their choice, so the agent present did not
see it. Now every agent of the collecting entity sees the entity's queue
(filtered by counter), and takes a payment with a short, renewable lease:

    claim  — one conditional UPDATE (… AND claimable … RETURNING)
    next   — oldest claimable payment, SELECT … FOR UPDATE SKIP LOCKED
    renew  — holder only, live lease only
    release— holder, or a supervisor of the entity (force release)

Validating / rejecting requires holding the lease (or being a supervisor of
the entity) — see admin_routes._authorize_counter_action. Another agent's
identity is never exposed: items only say "claimed by me / by someone else".
"""

import base64
import binascii
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID

METHODS = ("cash", "check")
AGENT_STATUSES = ("pending_agent_review",)
SUPERVISOR_STATUSES = ("pending_agent_review", "escalated_supervisor")

NOT_FOUND_DETAIL = "Pago no encontrado en su cola / Payment not found in your queue"


class QueueError(Exception):
    """Base of queue errors; routes map each subclass to an HTTP status."""


class QueueNotFound(QueueError):
    pass


class QueueInvalidStatus(QueueError):
    pass


class QueueClaimedByOther(QueueError):
    def __init__(self, claim_expires_at: Optional[datetime]):
        super().__init__("claimed by another agent")
        self.claim_expires_at = claim_expires_at


class QueueClaimLimit(QueueError):
    def __init__(self, limit: int):
        super().__init__(f"claim limit {limit} reached")
        self.limit = limit


class QueueBadSite(QueueError):
    pass


@dataclass(frozen=True)
class QueueCaller:
    profile_id: str
    entity_code: Optional[str]
    location_id: Optional[str]
    is_main_office: bool
    is_supervisor: bool
    is_global: bool  # treasury.view_all

    @property
    def statuses(self) -> Tuple[str, ...]:
        return SUPERVISOR_STATUSES if (self.is_supervisor or self.is_global) else AGENT_STATUSES


def _settings():
    from app.config import get_settings
    return get_settings()


def lease_minutes() -> int:
    return int(getattr(_settings(), "TREASURY_CLAIM_LEASE_MINUTES", 15))


def max_claims() -> int:
    return int(getattr(_settings(), "TREASURY_MAX_ACTIVE_CLAIMS", 3))


# ---------------------------------------------------------------- cursor

def encode_cursor(created_at: datetime, payment_id: Any) -> str:
    raw = f"{created_at.isoformat()}|{payment_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: Optional[str]) -> Optional[Tuple[datetime, UUID]]:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        created, pid = base64.urlsafe_b64decode(padded.encode()).decode().split("|", 1)
        return datetime.fromisoformat(created), UUID(pid)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise QueueBadSite("invalid cursor")


# ---------------------------------------------------------------- filters

class _Params:
    """Positional parameter builder for asyncpg ($1, $2, …)."""

    def __init__(self):
        self.values: List[Any] = []

    def add(self, value: Any) -> str:
        self.values.append(value)
        return f"${len(self.values)}"


async def resolve_site(db, caller: QueueCaller, site: Optional[str]) -> Optional[str]:
    """Counter filter: None = every counter of the caller's scope."""
    site = (site or "mine").strip()
    if site == "all":
        return None
    if site == "mine":
        if not caller.location_id or caller.is_main_office:
            return None
        return caller.location_id
    try:
        location = str(UUID(site))
    except ValueError:
        raise QueueBadSite("invalid site")
    if caller.is_global:
        return location
    ok = await db.fetchval(
        """
        SELECT 1 FROM entity_locations el
        JOIN entities e ON e.id = el.entity_id
        WHERE el.id = $1::uuid AND e.code = $2
        """,
        location, caller.entity_code,
    )
    if not ok:
        raise QueueBadSite("site outside your entity")
    return location


def _scope_sql(p: _Params, caller: QueueCaller, method: Optional[str]) -> str:
    """WHERE fragment shared by every queue query (alias sp)."""
    clauses = [
        f"sp.workflow_status::text = ANY({p.add(list(caller.statuses))}::text[])",
        f"sp.payment_method::text = ANY({p.add([method] if method in METHODS else list(METHODS))}::text[])",
    ]
    if not caller.is_global:
        clauses.append(f"sp.entity_code = {p.add(caller.entity_code)}")
    return " AND ".join(clauses)


def _site_sql(p: _Params, location: Optional[str]) -> str:
    if location is None:
        return ""
    # A payment whose counter is unknown stays visible at every counter.
    return f" AND (sp.treasury_location_id = {p.add(location)}::uuid OR sp.treasury_location_id IS NULL)"


_CLAIMABLE = (
    "(sp.claimed_by_agent_id IS NULL OR sp.claim_expires_at < NOW() "
    "OR sp.claimed_by_agent_id = {me}::uuid)"
)

_ITEM_SELECT = """
    SELECT sp.id, sp.payment_reference, sp.total_amount, sp.currency,
           sp.payment_method::text AS payment_method,
           sp.workflow_status::text AS workflow_status,
           sp.created_at, sp.sla_target_date,
           sp.claimed_by_agent_id, sp.claim_expires_at,
           sp.treasury_location_id, el.location_name AS treasury_location_name,
           COALESCE(NULLIF(TRIM(u.full_name), ''),
                    NULLIF(TRIM(CONCAT_WS(' ', u.first_name, u.last_name)), '')) AS payer_name,
           sr.reference AS service_reference, sr.workflow_code,
           br.reference AS batch_reference
    FROM service_payments sp
    LEFT JOIN users u ON u.id = sp.user_id
    LEFT JOIN service_requests sr ON sr.id = sp.service_request_id
    LEFT JOIN batch_requests br ON br.id = sp.batch_id
    LEFT JOIN entity_locations el ON el.id = sp.treasury_location_id
"""


def _iso(value) -> Optional[str]:
    return value.isoformat() if value is not None else None


def to_item(row, caller: QueueCaller, now: Optional[datetime] = None) -> Dict[str, Any]:
    from datetime import timezone

    now = now or datetime.now(timezone.utc)
    holder = row["claimed_by_agent_id"]
    expires = row["claim_expires_at"]
    live = holder is not None and expires is not None and expires > now
    mine = live and str(holder) == str(caller.profile_id)
    return {
        "payment_id": str(row["id"]),
        "payment_reference": row["payment_reference"],
        "amount": float(row["total_amount"] or 0),
        "currency": row["currency"],
        "payment_method": row["payment_method"],
        "workflow_status": row["workflow_status"],
        "created_at": _iso(row["created_at"]),
        "sla_target_date": _iso(row["sla_target_date"]),
        "payer_name": row["payer_name"],
        "service_reference": row["service_reference"],
        "workflow_code": row["workflow_code"],
        "batch_reference": row["batch_reference"],
        "treasury_location_id": str(row["treasury_location_id"]) if row["treasury_location_id"] else None,
        "treasury_location_name": row["treasury_location_name"],
        "claimed_by_me": mine,
        "claimed_by_other": live and not mine,
        "claim_expires_at": _iso(expires) if live else None,
    }


# ---------------------------------------------------------------- reads

async def list_queue(
    db,
    caller: QueueCaller,
    site: Optional[str] = "mine",
    method: Optional[str] = None,
    cursor: Optional[str] = None,
    limit: int = 20,
) -> Dict[str, Any]:
    limit = max(1, min(int(limit), 50))
    location = await resolve_site(db, caller, site)
    after = decode_cursor(cursor)

    p = _Params()
    where = _scope_sql(p, caller, method) + _site_sql(p, location)
    keyset = ""
    if after:
        keyset = f" AND (sp.created_at, sp.id) > ({p.add(after[0])}::timestamptz, {p.add(after[1])}::uuid)"
    rows = await db.fetch(
        f"{_ITEM_SELECT} WHERE {where}{keyset} "
        f"ORDER BY sp.created_at, sp.id LIMIT {p.add(limit + 1)}",
        *p.values,
    )
    more = len(rows) > limit
    rows = rows[:limit]

    c = _Params()
    entity_where = _scope_sql(c, caller, method)
    site_where = entity_where + _site_sql(c, location)
    me = c.add(caller.profile_id)
    counts = await db.fetchrow(
        f"""
        SELECT
          (SELECT count(*) FROM service_payments sp WHERE {site_where}) AS site,
          (SELECT COALESCE(sum(sp.total_amount), 0) FROM service_payments sp WHERE {site_where}) AS site_amount,
          (SELECT count(*) FROM service_payments sp WHERE {entity_where}) AS entity,
          (SELECT count(*) FROM service_payments sp
            WHERE sp.claimed_by_agent_id = {me}::uuid AND sp.claim_expires_at > NOW()) AS mine
        """,
        *c.values,
    )
    return {
        "items": [to_item(r, caller) for r in rows],
        "next_cursor": encode_cursor(rows[-1]["created_at"], rows[-1]["id"]) if more and rows else None,
        "counts": {k: int(counts[k] or 0) for k in ("site", "entity", "mine")},
        # Total over the whole site queue (not just this page) for dashboards.
        "site_amount": float(counts["site_amount"] or 0),
    }


async def lookup(db, caller: QueueCaller, q: str) -> List[Dict[str, Any]]:
    """Exact match on a payment reference, a batch reference, or an
    authentic slip QR (FACILPAY|ref|token). Forged QR = not found."""
    from app.modules.payments.services.payment_slip_service import QR_PREFIX, parse_slip_qr

    q = (q or "").strip()
    if not q or len(q) > 200:
        raise QueueNotFound(NOT_FOUND_DETAIL)
    if q.upper().startswith(f"{QR_PREFIX}|"):
        reference = parse_slip_qr(q)
        if not reference:
            raise QueueNotFound(NOT_FOUND_DETAIL)
    else:
        reference = q
    reference = reference.upper()

    p = _Params()
    where = _scope_sql(p, caller, None)
    ref = p.add(reference)
    rows = await db.fetch(
        f"{_ITEM_SELECT} WHERE {where} "
        f"AND (UPPER(sp.payment_reference) = {ref} OR UPPER(br.reference) = {ref}) "
        f"ORDER BY sp.created_at, sp.id LIMIT 200",
        *p.values,
    )
    if not rows:
        raise QueueNotFound(NOT_FOUND_DETAIL)
    return [to_item(r, caller) for r in rows]


# ---------------------------------------------------------------- writes

async def _lock_caller(db, caller: QueueCaller) -> None:
    """Serialises one agent's claims so the active-claim cap cannot be
    exceeded by two concurrent requests (other agents are not blocked)."""
    await db.execute(
        "SELECT pg_advisory_xact_lock(hashtext('treasury-claim:' || $1))",
        str(caller.profile_id),
    )


async def _live_claims(db, caller: QueueCaller, exclude: Optional[str] = None) -> int:
    return int(await db.fetchval(
        """
        SELECT count(*) FROM service_payments
        WHERE claimed_by_agent_id = $1::uuid AND claim_expires_at > NOW()
          AND ($2::uuid IS NULL OR id <> $2::uuid)
        """,
        caller.profile_id, exclude,
    ) or 0)


async def _audit(db, caller: QueueCaller, user_id: Optional[str], payment_id, action: str, status: str) -> None:
    await db.execute(
        """
        INSERT INTO payment_validation_audit
            (id, payment_id, agent_profile_id, agent_user_id, action,
             from_status, to_status, created_at)
        VALUES (gen_random_uuid(), $1::uuid, $2::uuid, $3::uuid,
                $4::agent_action_type, $5::payment_workflow_status,
                $5::payment_workflow_status, NOW())
        """,
        str(payment_id), caller.profile_id, user_id, action, status,
    )


async def _diagnose(db, caller: QueueCaller, payment_id: str) -> None:
    """Explain why a conditional UPDATE matched nothing (always raises)."""
    row = await db.fetchrow(
        """
        SELECT entity_code, workflow_status::text AS workflow_status,
               payment_method::text AS payment_method,
               claimed_by_agent_id, claim_expires_at
        FROM service_payments WHERE id = $1::uuid
        """,
        payment_id,
    )
    if (
        not row
        or row["payment_method"] not in METHODS
        or (not caller.is_global and row["entity_code"] != caller.entity_code)
    ):
        raise QueueNotFound(NOT_FOUND_DETAIL)
    if row["workflow_status"] not in caller.statuses:
        raise QueueInvalidStatus(row["workflow_status"])
    raise QueueClaimedByOther(row["claim_expires_at"])


async def claim(db, caller: QueueCaller, payment_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    try:
        payment_id = str(UUID(str(payment_id)))
    except ValueError:
        raise QueueNotFound(NOT_FOUND_DETAIL)
    async with db.transaction():
        await _lock_caller(db, caller)
        if await _live_claims(db, caller, exclude=payment_id) >= max_claims():
            raise QueueClaimLimit(max_claims())
        p = _Params()
        pid = p.add(payment_id)
        me = p.add(caller.profile_id)
        lease = p.add(lease_minutes())
        where = _scope_sql(p, caller, None)
        row = await db.fetchrow(
            f"""
            UPDATE service_payments sp
            SET claimed_by_agent_id = {me}::uuid,
                claim_expires_at = NOW() + make_interval(mins => {lease}::int),
                assigned_agent_id = {me}::uuid,
                assigned_at = NOW(),
                updated_at = NOW()
            WHERE sp.id = {pid}::uuid AND {where}
              AND {_CLAIMABLE.format(me=me)}
            RETURNING sp.claim_expires_at, sp.workflow_status::text AS workflow_status,
                      (SELECT o.claimed_by_agent_id FROM service_payments o WHERE o.id = sp.id) AS previous_holder
            """,
            *p.values,
        )
        if not row:
            await _diagnose(db, caller, payment_id)
        if str(row["previous_holder"]) != str(caller.profile_id):
            await _audit(db, caller, user_id, payment_id, "lock_for_review", row["workflow_status"])
    return {"payment_id": payment_id, "claim_expires_at": _iso(row["claim_expires_at"])}


async def claim_next(
    db, caller: QueueCaller, site: Optional[str] = "mine", method: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    location = await resolve_site(db, caller, site)
    async with db.transaction():
        await _lock_caller(db, caller)
        if await _live_claims(db, caller) >= max_claims():
            raise QueueClaimLimit(max_claims())
        p = _Params()
        where = _scope_sql(p, caller, method) + _site_sql(p, location)
        target = await db.fetchrow(
            f"""
            SELECT sp.id FROM service_payments sp
            WHERE {where}
              AND (sp.claimed_by_agent_id IS NULL OR sp.claim_expires_at < NOW())
            ORDER BY sp.created_at, sp.id
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """,
            *p.values,
        )
        if not target:
            return None
        lease = lease_minutes()
        await db.execute(
            """
            UPDATE service_payments
            SET claimed_by_agent_id = $2::uuid,
                claim_expires_at = NOW() + make_interval(mins => $3::int),
                assigned_agent_id = $2::uuid,
                assigned_at = NOW(),
                updated_at = NOW()
            WHERE id = $1
            """,
            target["id"], caller.profile_id, lease,
        )
        row = await db.fetchrow(f"{_ITEM_SELECT} WHERE sp.id = $1", target["id"])
        await _audit(db, caller, user_id, target["id"], "lock_for_review", row["workflow_status"])
    return to_item(row, caller)


async def renew(db, caller: QueueCaller, payment_id: str) -> Dict[str, Any]:
    try:
        payment_id = str(UUID(str(payment_id)))
    except ValueError:
        raise QueueNotFound(NOT_FOUND_DETAIL)
    expires = await db.fetchval(
        """
        UPDATE service_payments
        SET claim_expires_at = NOW() + make_interval(mins => $3::int), updated_at = NOW()
        WHERE id = $1::uuid AND claimed_by_agent_id = $2::uuid AND claim_expires_at > NOW()
        RETURNING claim_expires_at
        """,
        payment_id, caller.profile_id, lease_minutes(),
    )
    if expires is None:
        await _diagnose(db, caller, payment_id)
    return {"payment_id": payment_id, "claim_expires_at": _iso(expires)}


async def release(db, caller: QueueCaller, payment_id: str, user_id: Optional[str] = None) -> Dict[str, Any]:
    try:
        payment_id = str(UUID(str(payment_id)))
    except ValueError:
        raise QueueNotFound(NOT_FOUND_DETAIL)
    force = caller.is_global or caller.is_supervisor
    async with db.transaction():
        p = _Params()
        pid = p.add(payment_id)
        me = p.add(caller.profile_id)
        holder = f"sp.claimed_by_agent_id = {me}::uuid"
        if force:
            scope = "TRUE" if caller.is_global else f"sp.entity_code = {p.add(caller.entity_code)}"
            holder = f"({holder} OR (sp.claimed_by_agent_id IS NOT NULL AND {scope}))"
        row = await db.fetchrow(
            f"""
            UPDATE service_payments sp
            SET assigned_agent_id = CASE WHEN sp.assigned_agent_id = sp.claimed_by_agent_id
                                         THEN NULL ELSE sp.assigned_agent_id END,
                claimed_by_agent_id = NULL,
                claim_expires_at = NULL,
                updated_at = NOW()
            WHERE sp.id = {pid}::uuid AND {holder}
            RETURNING sp.workflow_status::text AS workflow_status
            """,
            *p.values,
        )
        if row:
            await _audit(db, caller, user_id, payment_id, "unlock_release", row["workflow_status"])
            return {"payment_id": payment_id, "released": True}
        current = await db.fetchrow(
            "SELECT entity_code, claimed_by_agent_id, claim_expires_at FROM service_payments WHERE id = $1::uuid",
            payment_id,
        )
    if not current or (not caller.is_global and current["entity_code"] != caller.entity_code):
        raise QueueNotFound(NOT_FOUND_DETAIL)
    if current["claimed_by_agent_id"] is None:
        return {"payment_id": payment_id, "released": True}  # idempotent
    raise QueueClaimedByOther(current["claim_expires_at"])


async def holds_live_claim(db, profile_id: str, payment_id: str) -> bool:
    return bool(await db.fetchval(
        """
        SELECT 1 FROM service_payments
        WHERE id = $1::uuid AND claimed_by_agent_id = $2::uuid AND claim_expires_at > NOW()
        """,
        str(payment_id), str(profile_id),
    ))


__all__ = [
    "QueueCaller", "QueueError", "QueueNotFound", "QueueInvalidStatus",
    "QueueClaimedByOther", "QueueClaimLimit", "QueueBadSite", "NOT_FOUND_DETAIL",
    "list_queue", "lookup", "claim", "claim_next", "renew", "release",
    "holds_live_claim", "encode_cursor", "decode_cursor", "resolve_site", "to_item",
]
