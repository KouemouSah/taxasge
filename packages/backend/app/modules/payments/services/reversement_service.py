"""Reversements — transfers of collected shares to their beneficiary (phase F3).

Decisions validated 2026-12-21 (.claude/plans/F3_REVERSEMENTS_2026-12-21.md):

- Shares come from `v_payment_shares` (migration 363): licence allocations,
  otherwise the whole payment for the entity of its service request.
- A share is owed when the money is really held by the collector
  (`is_held`: cash counted by a supervisor, electronic completed), the
  beneficiary differs from the collector and the beneficiary's policy is
  `transfer` (own budget). Everything else stays in the State budget.
- A batch takes every owed share held up to the end of its period (late
  bookings are never lost) and, as negative lines, the reversal of shares
  already transferred in an executed batch.
- draft → submitted → approved (four eyes) → executed (reference, value
  date, proof) → confirmed (beneficiary). Cancel up to approved releases the
  lines. An executed batch is never modified.

Concurrency (100+ agents): batch rows are locked FOR UPDATE for every
transition; creation takes a transaction advisory lock per (debtor,
beneficiary); a share sits in at most one active line (unique index), so
two concurrent creations cannot transfer the same money twice.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

import asyncpg
from loguru import logger

STATUSES = ("draft", "submitted", "approved", "executed", "confirmed", "cancelled")
LIVE = ("draft", "submitted", "approved")
POLICIES = ("transfer", "state_budget")
MAX_PROOF_BYTES = 5 * 1024 * 1024
PROOF_MIME = {
    b"%PDF-": "application/pdf",
    b"\x89PNG\r\n\x1a\n": "image/png",
    b"\xff\xd8\xff": "image/jpeg",
}
MIN_REASON = 10


class ReversementError(Exception):
    """Business refusal; str(e) is a stable code mapped to an HTTP status."""


# ------------------------------------------------------------------ access

@dataclass(frozen=True)
class ReversementAccess:
    user_id: UUID
    view_all: bool
    can_prepare: bool
    can_approve: bool
    entity_code: Optional[str]  # entity the user supervises (beneficiary view)

    @property
    def treasury(self) -> bool:
        return self.view_all or self.can_prepare or self.can_approve

    def can_read(self, batch: Dict[str, Any]) -> bool:
        if self.treasury:
            return True
        return bool(self.entity_code) and self.entity_code in (
            batch["beneficiary_entity_code"], batch["debtor_entity_code"])

    def entity_filter(self) -> Optional[str]:
        """None = every batch; else only batches of the supervised entity."""
        if self.treasury:
            return None
        if not self.entity_code:
            raise ReversementError("FORBIDDEN")
        return self.entity_code


async def resolve_access(conn, user_id) -> ReversementAccess:
    row = await conn.fetchrow("""
        WITH perms AS (
            SELECT p.name FROM user_permissions up
            JOIN permissions p ON p.id = up.permission_id
            WHERE up.user_id = $1::uuid AND COALESCE(up.granted, true)
              AND (up.expires_at IS NULL OR up.expires_at > now())
            UNION
            SELECT p.name FROM users u
            JOIN role_permissions rp ON rp.role_id = u.role_id AND rp.granted
            JOIN permissions p ON p.id = rp.permission_id
            WHERE u.id = $1::uuid
        )
        SELECT
            EXISTS (SELECT 1 FROM perms WHERE name = 'treasury.view_all') AS view_all,
            EXISTS (SELECT 1 FROM perms WHERE name = 'treasury.prepare_reversement') AS can_prepare,
            EXISTS (SELECT 1 FROM perms WHERE name = 'treasury.approve_reversement') AS can_approve,
            (SELECT e.code FROM agent_profiles ap
             JOIN entities e ON e.id = ap.entity_id
             WHERE ap.user_id = $1::uuid AND ap.is_active
               AND COALESCE(ap.is_supervisor, false)
             LIMIT 1) AS entity_code
    """, str(user_id))
    return ReversementAccess(
        user_id=UUID(str(user_id)),
        view_all=bool(row["view_all"]),
        can_prepare=bool(row["can_prepare"]),
        can_approve=bool(row["can_approve"]),
        entity_code=row["entity_code"],
    )


# ------------------------------------------------------------------ helpers

def _num(v: Any) -> float:
    return float(v) if isinstance(v, Decimal) else (v or 0)


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (date, datetime)) else v


def _is_production() -> bool:
    from app.config import get_settings
    return get_settings().ENVIRONMENT == "production"


def previous_month(today: date) -> tuple:
    first = today.replace(day=1)
    end = first - timedelta(days=1)
    return end.replace(day=1), end


def validate_period(period_start: date, period_end: date, today: Optional[date] = None) -> None:
    today = today or datetime.now(timezone.utc).date()
    if period_end < period_start:
        raise ReversementError("INVALID_PERIOD")
    if period_end >= today:
        # A period is reversed once closed: today's bookings may still move.
        raise ReversementError("PERIOD_NOT_CLOSED")
    if (period_end - period_start).days > 366:
        raise ReversementError("PERIOD_TOO_LONG")


def sniff_proof(content: bytes) -> str:
    if not content:
        raise ReversementError("PROOF_REQUIRED")
    if len(content) > MAX_PROOF_BYTES:
        raise ReversementError("PROOF_TOO_LARGE")
    for magic, mime in PROOF_MIME.items():
        if content.startswith(magic):
            return mime
    raise ReversementError("PROOF_TYPE_NOT_ALLOWED")


# Owed shares of a (debtor, beneficiary) pair held up to $3. Parameters:
# $1 debtor, $2 beneficiary, $3 held until (exclusive timestamp).
_OWED_SHARES = """
    SELECT s.share_kind, s.share_id, s.payment_id, s.amount, s.held_at
    FROM v_payment_shares s
    WHERE s.collector_entity_code = $1
      AND s.beneficiary_entity_code = $2
      AND s.is_held AND NOT s.is_reversed
      AND s.held_at < $3
      AND NOT EXISTS (
          SELECT 1 FROM reversement_lines l
          WHERE l.share_kind = s.share_kind AND l.share_id = s.share_id
            AND l.line_type = 'share' AND l.line_status = 'active')
"""

# Shares transferred by an executed batch whose payment was reversed since:
# deducted once (negative line).
_OWED_REVERSALS = """
    SELECT l.share_kind, l.share_id, l.payment_id, l.amount, l.held_at
    FROM reversement_lines l
    JOIN reversement_batches b ON b.id = l.batch_id
    JOIN v_payment_shares s ON s.share_kind = l.share_kind AND s.share_id = l.share_id
    WHERE b.debtor_entity_code = $1 AND b.beneficiary_entity_code = $2
      AND b.status IN ('executed', 'confirmed')
      AND l.line_type = 'share' AND l.line_status = 'active'
      AND s.is_reversed
      AND NOT EXISTS (
          SELECT 1 FROM reversement_lines r
          WHERE r.share_kind = l.share_kind AND r.share_id = l.share_id
            AND r.line_type = 'reversal' AND r.line_status = 'active')
"""


async def _event(conn, batch_id, action: str, actor, from_status, to_status,
                 details: Optional[Dict[str, Any]] = None) -> None:
    await conn.execute("""
        INSERT INTO reversement_events (batch_id, action, from_status, to_status, actor_id, details)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb)
    """, batch_id, action, from_status, to_status, actor,
        json.dumps(details or {}, default=str))


async def _lock(conn, batch_id: UUID) -> Dict[str, Any]:
    await conn.execute("SET LOCAL lock_timeout = '3s'")
    row = await conn.fetchrow(
        "SELECT * FROM reversement_batches WHERE id = $1 FOR UPDATE", batch_id)
    if not row:
        raise LookupError("REVERSEMENT_NOT_FOUND")
    return dict(row)


def _require(batch: Dict[str, Any], *allowed: str) -> None:
    if batch["status"] not in allowed:
        raise ReversementError("INVALID_STATUS")


async def _stale_lines(conn, batch_id: UUID) -> int:
    """Lines whose share changed since the batch was built: a share now
    reversed, or a reversal line whose payment is no longer reversed."""
    return await conn.fetchval("""
        SELECT COUNT(*) FROM reversement_lines l
        JOIN v_payment_shares s ON s.share_kind = l.share_kind AND s.share_id = l.share_id
        WHERE l.batch_id = $1 AND l.line_status = 'active'
          AND ((l.line_type = 'share' AND (s.is_reversed OR NOT s.is_held))
               OR (l.line_type = 'reversal' AND NOT s.is_reversed))
    """, batch_id)


async def _check_destination(conn, batch: Dict[str, Any]) -> Dict[str, Any]:
    if not batch["destination_account_id"]:
        raise ReversementError("NO_REVERSEMENT_ACCOUNT")
    acc = await conn.fetchrow("""
        SELECT id, entity_code, is_mock, is_active, accepts_reversement
        FROM entity_bank_accounts WHERE id = $1
    """, batch["destination_account_id"])
    if not acc or acc["entity_code"] != batch["beneficiary_entity_code"] \
            or not acc["is_active"] or not acc["accepts_reversement"]:
        raise ReversementError("NO_REVERSEMENT_ACCOUNT")
    if acc["is_mock"] and _is_production():
        raise ReversementError("MOCK_ACCOUNT_IN_PRODUCTION")
    return dict(acc)


async def _check_policy(conn, beneficiary: str) -> None:
    policy = await conn.fetchval("SELECT entity_reversement_policy($1)", beneficiary)
    if policy != "transfer":
        raise ReversementError("BENEFICIARY_NOT_TRANSFER")


# ------------------------------------------------------------------ service

DETAIL_LINES = 100  # first page embedded in the detail; the rest via /lines

_LINES_SQL = """
    SELECT l.id, l.share_kind, l.line_type, l.amount, l.held_at, l.line_status,
           sp.payment_reference, sp.payment_method::text AS payment_method,
           sp.receipt_number, sr.reference AS request_reference, sr.workflow_code
    FROM reversement_lines l
    JOIN service_payments sp ON sp.id = l.payment_id
    LEFT JOIN service_requests sr ON sr.id = sp.service_request_id
    WHERE l.batch_id = $1 AND l.line_status = 'active'
    ORDER BY l.line_type, l.held_at, sp.payment_reference, l.id"""


class ReversementService:

    # ---------------------------------------------------------- reading
    @staticmethod
    async def pending(conn, *, until: Optional[date] = None,
                      entity: Optional[str] = None) -> List[Dict[str, Any]]:
        """What is owed now per (debtor, beneficiary), shares held before
        `until` (default: today, i.e. up to yesterday) — dashboard + job."""
        until = until or datetime.now(timezone.utc).date()
        until_ts = datetime.combine(until, datetime.min.time(), tzinfo=timezone.utc)
        rows = await conn.fetch("""
            WITH tr AS (
                -- ~20 entities: the policy function runs per entity, never per share.
                SELECT code FROM entities WHERE entity_reversement_policy(code) = 'transfer'
            ),
            owed AS (
                SELECT s.collector_entity_code AS debtor, s.beneficiary_entity_code AS beneficiary,
                       COUNT(*) AS shares, COALESCE(SUM(s.amount), 0) AS amount,
                       MIN(s.held_at) AS oldest
                FROM v_payment_shares s
                WHERE s.beneficiary_entity_code IN (SELECT code FROM tr)
                  AND s.collector_entity_code <> s.beneficiary_entity_code
                  AND ($2::text IS NULL OR $2 IN (s.collector_entity_code, s.beneficiary_entity_code))
                  AND s.is_held AND NOT s.is_reversed AND s.held_at < $1
                  AND NOT EXISTS (
                      SELECT 1 FROM reversement_lines l
                      WHERE l.share_kind = s.share_kind AND l.share_id = s.share_id
                        AND l.line_type = 'share' AND l.line_status = 'active')
                GROUP BY 1, 2
            ),
            rev AS (
                SELECT b.debtor_entity_code AS debtor, b.beneficiary_entity_code AS beneficiary,
                       -- deducted: transferred share lines are positive
                       COUNT(*) AS reversals, -COALESCE(SUM(l.amount), 0) AS amount
                FROM reversement_lines l
                JOIN reversement_batches b ON b.id = l.batch_id
                JOIN v_payment_shares s ON s.share_kind = l.share_kind AND s.share_id = l.share_id
                WHERE b.status IN ('executed', 'confirmed') AND l.line_type = 'share'
                  AND l.line_status = 'active' AND s.is_reversed
                  AND NOT EXISTS (
                      SELECT 1 FROM reversement_lines r
                      WHERE r.share_kind = l.share_kind AND r.share_id = l.share_id
                        AND r.line_type = 'reversal' AND r.line_status = 'active')
                  AND ($2::text IS NULL OR $2 IN (b.debtor_entity_code, b.beneficiary_entity_code))
                GROUP BY 1, 2
            ),
            live AS (
                SELECT debtor_entity_code AS debtor, beneficiary_entity_code AS beneficiary,
                       COUNT(*) AS live_batches, COALESCE(SUM(total_amount), 0) AS live_amount
                FROM reversement_batches WHERE status IN ('draft', 'submitted', 'approved')
                GROUP BY 1, 2
            )
            SELECT COALESCE(o.debtor, r.debtor) AS debtor,
                   COALESCE(o.beneficiary, r.beneficiary) AS beneficiary,
                   COALESCE(e.name, COALESCE(o.beneficiary, r.beneficiary)) AS beneficiary_name,
                   COALESCE(o.shares, 0) AS shares, COALESCE(o.amount, 0) AS owed,
                   COALESCE(r.reversals, 0) AS reversals, COALESCE(r.amount, 0) AS reversal_amount,
                   o.oldest,
                   COALESCE(lv.live_batches, 0) AS live_batches, COALESCE(lv.live_amount, 0) AS live_amount,
                   entity_reversement_account(COALESCE(o.beneficiary, r.beneficiary)) IS NOT NULL AS has_account
            FROM owed o
            FULL JOIN rev r ON r.debtor = o.debtor AND r.beneficiary = o.beneficiary
            LEFT JOIN live lv ON lv.debtor = COALESCE(o.debtor, r.debtor)
                             AND lv.beneficiary = COALESCE(o.beneficiary, r.beneficiary)
            LEFT JOIN entities e ON e.code = COALESCE(o.beneficiary, r.beneficiary)
            ORDER BY 1, 2
        """, until_ts, entity)
        return [{
            "debtor_entity_code": r["debtor"],
            "beneficiary_entity_code": r["beneficiary"],
            "beneficiary_name": r["beneficiary_name"],
            "shares": r["shares"],
            "owed": _num(r["owed"]),
            "reversals": r["reversals"],
            "reversal_amount": _num(r["reversal_amount"]),
            "net": _num(r["owed"]) + _num(r["reversal_amount"]),
            "oldest_held_at": _iso(r["oldest"]),
            "live_batches": r["live_batches"],
            "live_amount": _num(r["live_amount"]),
            "has_account": r["has_account"],
        } for r in rows]

    @staticmethod
    async def list_batches(conn, *, entity: Optional[str], status: Optional[str] = None,
                           beneficiary: Optional[str] = None, q: Optional[str] = None,
                           limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        if status and status not in STATUSES:
            raise ReversementError("INVALID_STATUS")
        pattern = None
        if q and q.strip():
            # ILIKE metacharacters escaped: the search is literal.
            pattern = "%" + re.sub(r"([\\%_])", r"\\\1", q.strip()) + "%"
        where = ["($1::text IS NULL OR $1 IN (b.debtor_entity_code, b.beneficiary_entity_code))",
                 "($2::text IS NULL OR b.status = $2)",
                 "($3::text IS NULL OR b.beneficiary_entity_code = $3)",
                 "($4::text IS NULL OR b.reference ILIKE $4 OR b.transfer_reference ILIKE $4)"]
        cond = " AND ".join(where)
        total = await conn.fetchval(
            f"SELECT COUNT(*) FROM reversement_batches b WHERE {cond}",
            entity, status, beneficiary, pattern)
        rows = await conn.fetch(f"""
            SELECT b.id, b.reference, b.debtor_entity_code, b.beneficiary_entity_code,
                   COALESCE(e.name, b.beneficiary_entity_code) AS beneficiary_name,
                   b.period_start, b.period_end, b.origin, b.status, b.currency,
                   b.total_amount, b.lines_count, b.transfer_reference, b.value_date,
                   b.created_at, b.submitted_at, b.approved_at, b.executed_at, b.confirmed_at,
                   b.cancelled_at,
                   (b.status = 'approved' AND b.approved_at < now() - make_interval(days => COALESCE(
                        (SELECT (rule_value #>> '{{}}')::int FROM system_rules
                         WHERE rule_code = 'REVERSEMENT_EXECUTION_SLA_DAYS' AND is_active LIMIT 1), 10)))
                       AS overdue
            FROM reversement_batches b
            LEFT JOIN entities e ON e.code = b.beneficiary_entity_code
            WHERE {cond}
            ORDER BY CASE b.status WHEN 'submitted' THEN 0 WHEN 'approved' THEN 1
                                   WHEN 'draft' THEN 2 WHEN 'executed' THEN 3 ELSE 4 END,
                     b.updated_at DESC
            LIMIT $5 OFFSET $6
        """, entity, status, beneficiary, pattern, limit, offset)
        return {"total": total, "items": [ReversementService._public(r) for r in rows]}

    @staticmethod
    async def summary(conn, *, entity: Optional[str]) -> Dict[str, Any]:
        """KPI band in one scoped query (counts, amounts, overdue)."""
        rows = await conn.fetch("""
            WITH sla AS (
                SELECT COALESCE((SELECT (rule_value #>> '{}')::int FROM system_rules
                                 WHERE rule_code = 'REVERSEMENT_EXECUTION_SLA_DAYS'
                                   AND is_active LIMIT 1), 10) AS days)
            SELECT b.status, COUNT(*) AS n, COALESCE(SUM(b.total_amount), 0) AS amount,
                   COUNT(*) FILTER (WHERE b.status = 'approved'
                       AND b.approved_at < now() - make_interval(days => sla.days)) AS overdue
            FROM reversement_batches b CROSS JOIN sla
            WHERE $1::text IS NULL OR $1 IN (b.debtor_entity_code, b.beneficiary_entity_code)
            GROUP BY b.status
        """, entity)
        by_status = {s: {"count": 0, "amount": 0.0} for s in STATUSES}
        overdue = 0
        for r in rows:
            by_status[r["status"]] = {"count": int(r["n"]), "amount": float(r["amount"])}
            overdue += int(r["overdue"])
        return {"by_status": by_status, "overdue": overdue}

    @staticmethod
    async def lines(conn, batch_id: UUID, *, limit: int = 100, offset: int = 0) -> Dict[str, Any]:
        """Active lines of one batch, paged (caller has checked read access)."""
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM reversement_lines WHERE batch_id = $1 AND line_status = 'active'",
            batch_id)
        rows = await conn.fetch(_LINES_SQL + " LIMIT $2 OFFSET $3", batch_id, limit, offset)
        return {"total": total, "items": [ReversementService._public(r) for r in rows]}

    @staticmethod
    def _public(row) -> Dict[str, Any]:
        d = dict(row)
        for k, v in list(d.items()):
            if isinstance(v, UUID):
                d[k] = str(v)
            elif isinstance(v, Decimal):
                d[k] = float(v)
            elif isinstance(v, (date, datetime)):
                d[k] = v.isoformat()
        return d

    @staticmethod
    async def detail(conn, batch_id: UUID, access: ReversementAccess) -> Dict[str, Any]:
        from app.modules.payments.services.bank_account_service import mask_number

        row = await conn.fetchrow("""
            SELECT b.*, COALESCE(e.name, b.beneficiary_entity_code) AS beneficiary_name,
                   COALESCE(d.name, b.debtor_entity_code) AS debtor_name,
                   da.bank_code AS destination_bank, da.account_number AS destination_number,
                   da.label AS destination_label, da.is_mock AS destination_is_mock,
                   sa.bank_code AS source_bank, sa.account_number AS source_number,
                   cu.full_name AS created_by_name, su.full_name AS submitted_by_name,
                   au.full_name AS approved_by_name, xu.full_name AS executed_by_name,
                   fu.full_name AS confirmed_by_name, ku.full_name AS cancelled_by_name
            FROM reversement_batches b
            LEFT JOIN entities e ON e.code = b.beneficiary_entity_code
            LEFT JOIN entities d ON d.code = b.debtor_entity_code
            LEFT JOIN entity_bank_accounts da ON da.id = b.destination_account_id
            LEFT JOIN entity_bank_accounts sa ON sa.id = b.source_account_id
            LEFT JOIN users cu ON cu.id = b.created_by
            LEFT JOIN users su ON su.id = b.submitted_by
            LEFT JOIN users au ON au.id = b.approved_by
            LEFT JOIN users xu ON xu.id = b.executed_by
            LEFT JOIN users fu ON fu.id = b.confirmed_by
            LEFT JOIN users ku ON ku.id = b.cancelled_by
            WHERE b.id = $1
        """, batch_id)
        if not row or not access.can_read(dict(row)):
            # Same answer for "absent" and "not yours" (no enumeration).
            raise LookupError("REVERSEMENT_NOT_FOUND")
        d = dict(row)
        d["destination_account_masked"] = mask_number(d.pop("destination_number", None))
        d["source_account_masked"] = mask_number(d.pop("source_number", None))
        d.pop("proof_file_path", None)
        d["has_proof"] = bool(row["proof_file_path"])
        page = await ReversementService.lines(conn, batch_id, limit=DETAIL_LINES)
        events = await conn.fetch("""
            SELECT ev.action, ev.from_status, ev.to_status, ev.details, ev.created_at,
                   u.full_name AS actor_name
            FROM reversement_events ev LEFT JOIN users u ON u.id = ev.actor_id
            WHERE ev.batch_id = $1 ORDER BY ev.created_at, ev.id
        """, batch_id)
        out = ReversementService._public(d)
        out["lines"] = page["items"]
        out["lines_total"] = page["total"]
        out["events"] = [{
            **ReversementService._public({k: v for k, v in dict(e).items() if k != "details"}),
            "details": json.loads(e["details"]) if isinstance(e["details"], str) else (e["details"] or {}),
        } for e in events]
        out["stale_lines"] = await _stale_lines(conn, batch_id) if d["status"] in LIVE else 0
        out["permissions"] = ReversementService.allowed_actions(d, access)
        return out

    @staticmethod
    def allowed_actions(batch: Dict[str, Any], access: ReversementAccess) -> List[str]:
        """Actions the UI may offer (the service re-checks every one)."""
        s, uid = batch["status"], access.user_id
        acts: List[str] = []
        if access.can_prepare and s == "draft":
            acts += ["refresh", "submit"]
        if access.can_approve and s == "submitted" \
                and uid not in (batch.get("created_by"), batch.get("submitted_by")):
            acts += ["approve", "return"]
        if (access.can_prepare or access.can_approve) and s == "approved":
            acts.append("execute")
        if (access.can_prepare or access.can_approve) and s in LIVE:
            acts.append("cancel")
        if s == "executed" and uid != batch.get("executed_by") and (
                access.entity_code == batch["beneficiary_entity_code"] or access.can_approve):
            acts.append("confirm")
        if s in ("approved", "executed", "confirmed") and access.treasury:
            acts.append("transfer_order")
        return acts

    # ---------------------------------------------------------- building
    @staticmethod
    async def _fill_lines(conn, batch: Dict[str, Any]) -> Dict[str, Any]:
        until = datetime.combine(batch["period_end"] + timedelta(days=1),
                                 datetime.min.time(), tzinfo=timezone.utc)
        debtor, beneficiary = batch["debtor_entity_code"], batch["beneficiary_entity_code"]
        shares = await conn.fetch(_OWED_SHARES, debtor, beneficiary, until)
        reversals = await conn.fetch(_OWED_REVERSALS, debtor, beneficiary)
        if not shares and not reversals:
            raise ReversementError("NOTHING_TO_TRANSFER")
        total = sum((Decimal(r["amount"]) for r in shares), Decimal(0)) \
            - sum((Decimal(r["amount"]) for r in reversals), Decimal(0))
        if total <= 0:
            # Reversals exceed what is owed: kept pending until new shares
            # cover them (a negative transfer does not exist).
            raise ReversementError("NEGATIVE_BALANCE")
        records = [(batch["id"], r["share_kind"], r["share_id"], r["payment_id"], "share",
                    r["amount"], r["held_at"]) for r in shares]
        records += [(batch["id"], r["share_kind"], r["share_id"], r["payment_id"], "reversal",
                     -Decimal(r["amount"]), r["held_at"]) for r in reversals]
        try:
            await conn.executemany("""
                INSERT INTO reversement_lines (batch_id, share_kind, share_id, payment_id,
                                               line_type, amount, held_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
            """, records)
        except asyncpg.UniqueViolationError:
            raise ReversementError("SHARES_ALREADY_IN_BATCH")
        await conn.execute("""
            UPDATE reversement_batches SET total_amount = $2, lines_count = $3, updated_at = now()
            WHERE id = $1
        """, batch["id"], total, len(records))
        return {"total_amount": float(total), "lines_count": len(records),
                "shares": len(shares), "reversals": len(reversals)}

    @staticmethod
    async def create(conn, *, debtor: str, beneficiary: str, period_start: date,
                     period_end: date, actor: Optional[UUID], origin: str = "manual",
                     notes: Optional[str] = None) -> Dict[str, Any]:
        debtor, beneficiary = debtor.upper(), beneficiary.upper()
        if debtor == beneficiary:
            raise ReversementError("SAME_ENTITY")
        validate_period(period_start, period_end)
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '3s'")
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                               f"reversement:{debtor}:{beneficiary}")
            exists = await conn.fetchval(
                "SELECT COUNT(*) FROM entities WHERE code = ANY($1::text[])", [debtor, beneficiary])
            if exists != 2:
                raise ReversementError("ENTITY_NOT_FOUND")
            await _check_policy(conn, beneficiary)
            reference = f"REV-{period_end:%Y%m}-{beneficiary[:8]}-{uuid.uuid4().hex[:6].upper()}"
            try:
                row = await conn.fetchrow("""
                    INSERT INTO reversement_batches (reference, debtor_entity_code, beneficiary_entity_code,
                        period_start, period_end, origin, destination_account_id, created_by, notes)
                    VALUES ($1, $2::varchar, $3::varchar, $4, $5, $6, entity_reversement_account($3::text), $7, $8)
                    RETURNING *
                """, reference, debtor, beneficiary, period_start, period_end, origin, actor, notes)
            except asyncpg.UniqueViolationError:
                raise ReversementError("BATCH_ALREADY_EXISTS_FOR_PERIOD")
            batch = dict(row)
            filled = await ReversementService._fill_lines(conn, batch)
            await _event(conn, batch["id"], "created", actor, None, "draft",
                         {"origin": origin, **filled})
        return {"id": str(batch["id"]), "reference": reference, "status": "draft", **filled}

    @staticmethod
    async def refresh(conn, batch_id: UUID, actor: UUID) -> Dict[str, Any]:
        async with conn.transaction():
            b = await _lock(conn, batch_id)
            _require(b, "draft")
            await conn.execute("""
                UPDATE reversement_lines SET line_status = 'released'
                WHERE batch_id = $1 AND line_status = 'active'
            """, batch_id)
            await conn.execute("""
                UPDATE reversement_batches
                SET destination_account_id = COALESCE(entity_reversement_account(beneficiary_entity_code),
                                                      destination_account_id),
                    updated_at = now()
                WHERE id = $1
            """, batch_id)
            filled = await ReversementService._fill_lines(conn, b)
            await _event(conn, batch_id, "refreshed", actor, "draft", "draft", filled)
        return {"id": str(batch_id), "status": "draft", **filled}

    # ---------------------------------------------------------- transitions
    @staticmethod
    async def submit(conn, batch_id: UUID, actor: UUID) -> Dict[str, Any]:
        async with conn.transaction():
            b = await _lock(conn, batch_id)
            _require(b, "draft")
            await _check_policy(conn, b["beneficiary_entity_code"])
            await _check_destination(conn, b)
            if await _stale_lines(conn, batch_id):
                raise ReversementError("SHARES_CHANGED")
            await conn.execute("""
                UPDATE reversement_batches
                SET status = 'submitted', submitted_by = $2, submitted_at = now(), updated_at = now()
                WHERE id = $1
            """, batch_id, actor)
            await _event(conn, batch_id, "submitted", actor, "draft", "submitted")
        await ReversementService._notify_approvers(conn, b, exclude=[actor, b["created_by"]])
        return {"id": str(batch_id), "status": "submitted"}

    @staticmethod
    async def send_back(conn, batch_id: UUID, actor: UUID, reason: str) -> Dict[str, Any]:
        if len((reason or "").strip()) < MIN_REASON:
            raise ReversementError("REASON_REQUIRED")
        async with conn.transaction():
            b = await _lock(conn, batch_id)
            _require(b, "submitted")
            if actor in (b["created_by"], b["submitted_by"]):
                raise ReversementError("FOUR_EYES")
            await conn.execute("""
                UPDATE reversement_batches
                SET status = 'draft', submitted_by = NULL, submitted_at = NULL, updated_at = now()
                WHERE id = $1
            """, batch_id)
            await _event(conn, batch_id, "returned", actor, "submitted", "draft",
                         {"reason": reason.strip()})
        return {"id": str(batch_id), "status": "draft"}

    @staticmethod
    async def approve(conn, batch_id: UUID, actor: UUID) -> Dict[str, Any]:
        async with conn.transaction():
            b = await _lock(conn, batch_id)
            _require(b, "submitted")
            if actor in (b["created_by"], b["submitted_by"]):
                raise ReversementError("FOUR_EYES")
            await _check_policy(conn, b["beneficiary_entity_code"])
            await _check_destination(conn, b)
            if await _stale_lines(conn, batch_id):
                raise ReversementError("SHARES_CHANGED")
            await conn.execute("""
                UPDATE reversement_batches
                SET status = 'approved', approved_by = $2, approved_at = now(), updated_at = now()
                WHERE id = $1
            """, batch_id, actor)
            await _event(conn, batch_id, "approved", actor, "submitted", "approved")
        return {"id": str(batch_id), "status": "approved"}

    @staticmethod
    async def execute(conn, batch_id: UUID, actor: UUID, *, transfer_reference: str,
                      value_date: date, source_account_id: Optional[UUID],
                      proof: bytes, proof_filename: str) -> Dict[str, Any]:
        reference = (transfer_reference or "").strip()
        if len(reference) < 4:
            raise ReversementError("TRANSFER_REFERENCE_REQUIRED")
        today = datetime.now(timezone.utc).date()
        if value_date > today + timedelta(days=5) or value_date < today - timedelta(days=60):
            raise ReversementError("INVALID_VALUE_DATE")
        mime = sniff_proof(proof)
        digest = hashlib.sha256(proof).hexdigest()

        # Pre-checks outside the transaction so the upload never holds a lock.
        b0 = await conn.fetchrow("SELECT * FROM reversement_batches WHERE id = $1", batch_id)
        if not b0:
            raise LookupError("REVERSEMENT_NOT_FOUND")
        _require(dict(b0), "approved")
        if value_date < b0["period_end"]:
            raise ReversementError("INVALID_VALUE_DATE")
        if source_account_id:
            owner = await conn.fetchval("""
                SELECT entity_code FROM entity_bank_accounts
                WHERE id = $1 AND is_active AND accepts_collection
            """, source_account_id)
            if owner != b0["debtor_entity_code"]:
                raise ReversementError("INVALID_SOURCE_ACCOUNT")
        path = await _upload_proof(str(actor), str(batch_id), proof_filename, proof, mime)

        try:
            async with conn.transaction():
                b = await _lock(conn, batch_id)
                _require(b, "approved")
                await _check_destination(conn, b)
                await conn.execute("""
                    UPDATE reversement_batches
                    SET status = 'executed', executed_by = $2, executed_at = now(),
                        transfer_reference = $3, value_date = $4, source_account_id = $5,
                        proof_file_path = $6, proof_sha256 = $7, updated_at = now()
                    WHERE id = $1
                """, batch_id, actor, reference, value_date, source_account_id, path, digest)
                await _event(conn, batch_id, "executed", actor, "approved", "executed",
                             {"transfer_reference": reference, "value_date": value_date.isoformat(),
                              "proof_sha256": digest})
        except BaseException:
            # Compensation: the batch was not executed (concurrent action,
            # lock timeout, mock account...), so the uploaded proof is orphan.
            await _delete_proof(path)
            raise
        await ReversementService._notify_beneficiary(conn, {**b, "transfer_reference": reference,
                                                             "value_date": value_date})
        return {"id": str(batch_id), "status": "executed"}

    @staticmethod
    async def confirm(conn, batch_id: UUID, access: ReversementAccess,
                      note: Optional[str]) -> Dict[str, Any]:
        async with conn.transaction():
            b = await _lock(conn, batch_id)
            if not access.can_read(b):
                raise LookupError("REVERSEMENT_NOT_FOUND")
            _require(b, "executed")
            if "confirm" not in ReversementService.allowed_actions(b, access):
                raise ReversementError("FORBIDDEN")
            await conn.execute("""
                UPDATE reversement_batches
                SET status = 'confirmed', confirmed_by = $2, confirmed_at = now(),
                    confirmation_note = $3, updated_at = now()
                WHERE id = $1
            """, batch_id, access.user_id, (note or "").strip() or None)
            await _event(conn, batch_id, "confirmed", access.user_id, "executed", "confirmed",
                         {"note": (note or "").strip()})
        return {"id": str(batch_id), "status": "confirmed"}

    @staticmethod
    async def cancel(conn, batch_id: UUID, actor: UUID, reason: str) -> Dict[str, Any]:
        reason = (reason or "").strip()
        if len(reason) < MIN_REASON:
            raise ReversementError("REASON_REQUIRED")
        async with conn.transaction():
            b = await _lock(conn, batch_id)
            _require(b, *LIVE)
            await conn.execute("""
                UPDATE reversement_lines SET line_status = 'released'
                WHERE batch_id = $1 AND line_status = 'active'
            """, batch_id)
            await conn.execute("""
                UPDATE reversement_batches
                SET status = 'cancelled', cancelled_by = $2, cancelled_at = now(),
                    cancel_reason = $3, updated_at = now()
                WHERE id = $1
            """, batch_id, actor, reason)
            await _event(conn, batch_id, "cancelled", actor, b["status"], "cancelled",
                         {"reason": reason})
        return {"id": str(batch_id), "status": "cancelled"}

    # ---------------------------------------------------------- policies
    @staticmethod
    async def policies(conn) -> List[Dict[str, Any]]:
        rows = await conn.fetch("""
            SELECT e.code AS entity_code, e.name, e.entity_type::text AS entity_type,
                   pe.code AS parent_code,
                   erp.policy AS own_policy, entity_reversement_policy(e.code) AS effective_policy,
                   erp.effective_from, erp.notes, erp.updated_at, u.full_name AS updated_by_name,
                   entity_reversement_account(e.code) IS NOT NULL AS has_account
            FROM entities e
            LEFT JOIN entities pe ON pe.id = e.parent_entity_id
            LEFT JOIN entity_reversement_policies erp ON erp.entity_code = e.code
            LEFT JOIN users u ON u.id = erp.updated_by
            WHERE e.is_active
            ORDER BY (entity_reversement_policy(e.code) = 'transfer') DESC, e.code
        """)
        return [ReversementService._public(r) for r in rows]

    @staticmethod
    async def set_policy(conn, entity_code: str, policy: Optional[str], actor: UUID,
                         notes: Optional[str]) -> Dict[str, Any]:
        """policy None = remove the own row (inherit from parent / State budget)."""
        code = entity_code.upper()
        if policy is not None and policy not in POLICIES:
            raise ReversementError("INVALID_POLICY")
        if code == "TESORO" and policy == "transfer":
            raise ReversementError("TREASURY_IS_STATE_BUDGET")
        async with conn.transaction():
            if not await conn.fetchval("SELECT 1 FROM entities WHERE code = $1", code):
                raise ReversementError("ENTITY_NOT_FOUND")
            old = await conn.fetchval(
                "SELECT policy FROM entity_reversement_policies WHERE entity_code = $1", code)
            if policy is None:
                await conn.execute("DELETE FROM entity_reversement_policies WHERE entity_code = $1", code)
            else:
                await conn.execute("""
                    INSERT INTO entity_reversement_policies (entity_code, policy, notes, updated_by, updated_at)
                    VALUES ($1, $2, $3, $4, now())
                    ON CONFLICT (entity_code) DO UPDATE
                    SET policy = EXCLUDED.policy, notes = EXCLUDED.notes,
                        updated_by = EXCLUDED.updated_by, updated_at = now(),
                        effective_from = CASE WHEN entity_reversement_policies.policy <> EXCLUDED.policy
                                              THEN current_date ELSE entity_reversement_policies.effective_from END
                """, code, policy, (notes or "").strip() or None, actor)
            await conn.execute("""
                INSERT INTO audit_logs (user_id, action, entity_type, entity_id,
                                        old_values, new_values, ip_address, created_at)
                VALUES ($1, 'reversement_policy_changed', 'entity', $2, $3::jsonb, $4::jsonb,
                        '0.0.0.0'::inet, now())
            """, actor, code, json.dumps({"policy": old}), json.dumps({"policy": policy}))
        return {"entity_code": code, "policy": policy,
                "effective_policy": await conn.fetchval("SELECT entity_reversement_policy($1)", code)}

    # ---------------------------------------------------------- jobs
    @staticmethod
    async def _rule_int(conn, code: str, default: int) -> int:
        try:
            v = await conn.fetchval("""
                SELECT (rule_value #>> '{}')::int FROM system_rules
                WHERE rule_code = $1 AND is_active LIMIT 1
            """, code)
            return int(v) if v is not None else default
        except Exception:
            return default

    @staticmethod
    async def propose_monthly(conn, today: Optional[date] = None) -> Dict[str, int]:
        """Drafts for the previous month, once the proposal day is reached.
        Idempotent: the live-period unique index makes a replay a no-op.
        Never submits nor approves anything."""
        today = today or datetime.now(timezone.utc).date()
        stats = {"created": 0, "skipped": 0, "errors": 0}
        day = await ReversementService._rule_int(conn, "REVERSEMENT_PROPOSAL_DAY", 2)
        if today.day < day:
            return stats
        p_start, p_end = previous_month(today)
        for pair in await ReversementService.pending(conn, until=p_end + timedelta(days=1)):
            if pair["net"] <= 0:
                continue
            exists = await conn.fetchval("""
                SELECT 1 FROM reversement_batches
                WHERE debtor_entity_code = $1 AND beneficiary_entity_code = $2
                  AND period_start = $3 AND period_end = $4 AND status <> 'cancelled'
            """, pair["debtor_entity_code"], pair["beneficiary_entity_code"], p_start, p_end)
            if exists:
                stats["skipped"] += 1
                continue
            try:
                await ReversementService.create(
                    conn, debtor=pair["debtor_entity_code"], beneficiary=pair["beneficiary_entity_code"],
                    period_start=p_start, period_end=p_end, actor=None, origin="auto")
                stats["created"] += 1
            except ReversementError as e:
                if str(e) in ("BATCH_ALREADY_EXISTS_FOR_PERIOD", "NOTHING_TO_TRANSFER",
                              "NEGATIVE_BALANCE", "SHARES_ALREADY_IN_BATCH"):
                    stats["skipped"] += 1
                else:
                    stats["errors"] += 1
                    logger.warning("Reversement proposal {}→{} refused: {}",
                                   pair["debtor_entity_code"], pair["beneficiary_entity_code"], e)
        return stats

    @staticmethod
    async def overdue_alerts(conn) -> int:
        """Approved batches past the execution deadline: one alert a day."""
        days = await ReversementService._rule_int(conn, "REVERSEMENT_EXECUTION_SLA_DAYS", 10)
        rows = await conn.fetch("""
            SELECT b.* FROM reversement_batches b
            WHERE b.status = 'approved' AND b.approved_at < now() - make_interval(days => $1)
              AND NOT EXISTS (
                  SELECT 1 FROM reversement_events ev
                  WHERE ev.batch_id = b.id AND ev.action = 'overdue_alert'
                    AND ev.created_at > now() - interval '23 hours')
        """, days)
        sent = 0
        for b in rows:
            await _event(conn, b["id"], "overdue_alert", None, "approved", "approved", {"days": days})
            elapsed = (datetime.now(timezone.utc) - b["approved_at"]).days
            sent += await ReversementService._notify_approvers(
                conn, dict(b), exclude=[], event="REVERSEMENT_OVERDUE", extra={"days": elapsed})
        return sent

    # ---------------------------------------------------------- notifications
    @staticmethod
    async def _recipients(conn, sql: str, *args) -> List[Dict[str, Any]]:
        return [dict(r) for r in await conn.fetch(sql, *args)]

    @staticmethod
    async def _notify_approvers(conn, batch: Dict[str, Any], *, exclude: List[Any],
                                event: str = "REVERSEMENT_TO_APPROVE",
                                extra: Optional[Dict[str, Any]] = None) -> int:
        """Never raises: a notification failure must not undo a transition."""
        try:
            from app.core.events import EventType

            rows = await ReversementService._recipients(conn, """
                SELECT DISTINCT u.id, u.email, u.phone_number, u.full_name, u.preferred_language
                FROM users u
                WHERE u.email IS NOT NULL AND u.status = 'active'
                  AND u.id <> ALL($1::uuid[])
                  AND (EXISTS (SELECT 1 FROM role_permissions rp JOIN permissions p ON p.id = rp.permission_id
                               WHERE rp.role_id = u.role_id AND rp.granted
                                 AND p.name = 'treasury.approve_reversement')
                       OR EXISTS (SELECT 1 FROM user_permissions up JOIN permissions p ON p.id = up.permission_id
                                  WHERE up.user_id = u.id AND COALESCE(up.granted, true)
                                    AND (up.expires_at IS NULL OR up.expires_at > now())
                                    AND p.name = 'treasury.approve_reversement'))
            """, [e for e in exclude if e])
            return ReversementService._publish(getattr(EventType, event), rows, batch, extra)
        except Exception as e:
            logger.error("Reversement approver notification failed: {}", e)
            return 0

    @staticmethod
    async def _notify_beneficiary(conn, batch: Dict[str, Any]) -> int:
        try:
            from app.core.events import EventType
            from app.modules.payments.services.bank_account_service import mask_number

            rows = await ReversementService._recipients(conn, """
                SELECT DISTINCT u.id, u.email, u.phone_number, u.full_name, u.preferred_language
                FROM agent_profiles ap
                JOIN users u ON u.id = ap.user_id
                JOIN entities e ON e.id = ap.entity_id
                WHERE e.code = $1 AND ap.is_active AND COALESCE(ap.is_supervisor, false)
                  AND u.email IS NOT NULL
            """, batch["beneficiary_entity_code"])
            number = await conn.fetchval(
                "SELECT account_number FROM entity_bank_accounts WHERE id = $1",
                batch["destination_account_id"])
            return ReversementService._publish(EventType.REVERSEMENT_EXECUTED, rows, batch, {
                "transfer_reference": batch.get("transfer_reference"),
                "value_date": _iso(batch.get("value_date")),
                "account": mask_number(number),
            })
        except Exception as e:
            logger.error("Reversement beneficiary notification failed: {}", e)
            return 0

    @staticmethod
    def _publish(event_type, rows: List[Dict[str, Any]], batch: Dict[str, Any],
                 extra: Optional[Dict[str, Any]]) -> int:
        from app.core.events import EventBus

        period = f"{_iso(batch['period_start'])} → {_iso(batch['period_end'])}"
        for r in rows:
            EventBus.publish_nowait(event_type, {
                "user_id": str(r["id"]),
                "user_email": r["email"],
                "user_phone": r["phone_number"],
                "user_name": r["full_name"],
                "preferred_language": r["preferred_language"] or "es",
                "metadata": {
                    "reference": batch["reference"],
                    "beneficiary": batch["beneficiary_entity_code"],
                    "period": period,
                    "amount": f"{_num(batch['total_amount']):,.0f}".replace(",", " "),
                    **(extra or {}),
                },
            })
        return len(rows)


# ------------------------------------------------------------------ storage

async def _upload_proof(user_id: str, batch_id: str, filename: str, content: bytes,
                        mime: str) -> str:
    from app.modules.documents.services.storage_service import (
        ensure_storage_initialized, firebase_storage_service,
    )
    safe_name = "".join(c for c in (filename or "proof") if c.isalnum() or c in "._-")[:80] or "proof"
    try:
        await ensure_storage_initialized()
        result = await firebase_storage_service.upload_user_document(
            user_id=user_id, application_id=batch_id, file=content,
            metadata={
                "filename": f"reversement-proof-{safe_name}", "mime_type": mime,
                "uploadedBy": user_id,
                "uploadedAt": datetime.now(timezone.utc).isoformat(),
                "applicationId": batch_id,
                "documentType": "reversement_proof",
            },
        )
    except Exception as e:
        logger.error("Reversement proof upload failed: {}", e)
        raise ReversementError("STORAGE_UNAVAILABLE")
    return result.file_path


async def _delete_proof(file_path: str) -> None:
    """Best effort: never masks the original error (failure is logged)."""
    try:
        from app.modules.documents.services.storage_service import firebase_storage_service
        if not await firebase_storage_service.delete_file(file_path):
            logger.error("Orphan reversement proof not deleted: {}", file_path)
    except Exception as e:
        logger.error("Orphan reversement proof not deleted: {} ({})", file_path, e)


async def proof_url(file_path: str) -> Optional[str]:
    """Short-lived URL generated at read time (never stored)."""
    try:
        from app.modules.documents.services.storage_service import (
            ensure_storage_initialized, firebase_storage_service,
        )
        await ensure_storage_initialized()
        blob = firebase_storage_service.bucket.blob(file_path)
        return firebase_storage_service.generate_signed_url(
            blob, expiration=timedelta(minutes=15), method="GET")
    except Exception as e:
        logger.warning("Signed URL failed for reversement proof: {}", e)
        return None
