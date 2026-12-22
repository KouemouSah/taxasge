"""Phase F4 — bank deposits of counted cash.

prepared ──send(slip + scan)──▶ in_transit ──statement line, same amount──▶ confirmed
    │                               │──statement line, other amount──▶ discrepancy ──resolve──▶ confirmed
    │                               │──manual (third person)────────▶ confirmed | discrepancy
    └──────────── cancel (reason) ◀─┘

* Only BOOKED sessions (counted by a supervisor) enter a deposit, all of
  ONE entity; a session is in at most one live deposit (unique index).
* Amount of a session = its count (cash + cheques) when counted, else the
  net of its ledger (historical sessions booked without a real count).
* Destination: an active collection account of the entity, TESORO's when
  the entity has none; MOCK accounts are refused in production.
* Four eyes (also a DB CHECK): a manual confirmation or a resolution is
  never made by the preparer nor the carrier.
* On confirmation, the payments of the sessions become 'deposited'.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

import asyncpg
from loguru import logger

from app.modules.payments.services import treasury_common as tc

STATUSES = ("prepared", "in_transit", "confirmed", "discrepancy", "cancelled")
LIVE = ("prepared", "in_transit", "discrepancy")
MIN_NOTE = 10
MAX_SESSIONS = 200

PERMS = ("treasury.view_all", "treasury.prepare_deposit", "treasury.reconcile")


class DepositError(ValueError):
    """str(e) is a stable code the API maps to an HTTP status."""


@dataclass(frozen=True)
class DepositAccess:
    user_id: UUID
    view_all: bool
    can_prepare: bool
    can_reconcile: bool
    entity_code: Optional[str]

    @property
    def treasury(self) -> bool:
        return self.view_all or self.can_reconcile

    def can_read(self, entity_code: str) -> bool:
        return self.treasury or (self.can_prepare and bool(self.entity_code)
                                 and self.entity_code == entity_code)

    def entity_filter(self) -> Optional[str]:
        if self.treasury:
            return None
        if not self.entity_code or not self.can_prepare:
            raise DepositError("FORBIDDEN")
        return self.entity_code


async def resolve_access(conn, user_id) -> DepositAccess:
    f = await tc.user_flags(conn, user_id, PERMS)
    return DepositAccess(
        user_id=UUID(str(user_id)),
        view_all=f["treasury.view_all"],
        can_prepare=f["treasury.prepare_deposit"],
        can_reconcile=f["treasury.reconcile"],
        entity_code=f["entity_code"],
    )


# Amount of a booked session (see module docstring).
SESSION_AMOUNT = """
    CASE WHEN cs.counted_cash IS NOT NULL
         THEN cs.counted_cash + COALESCE(cs.counted_check, 0)
         ELSE COALESCE((SELECT SUM(csp.amount) FROM cash_session_payments csp
                        WHERE csp.session_id = cs.id), 0)
    END"""


def cash_handlers(d: Dict[str, Any]) -> set:
    """People who handled the cash of a deposit (preparer, carrier, sender):
    four eyes — none of them ever confirms or resolves it."""
    return {d.get("prepared_by"), d.get("carried_by"), d.get("sent_by")} - {None}


async def _event(conn, deposit_id, action: str, actor, frm: Optional[str], to: Optional[str],
                 details: Optional[Dict[str, Any]] = None) -> None:
    await conn.execute("""
        INSERT INTO bank_deposit_events (deposit_id, action, from_status, to_status, actor_id, details)
        VALUES ($1, $2, $3, $4, $5, $6::jsonb)
    """, deposit_id, action, frm, to, actor, json.dumps(details or {}, default=str))


async def _lock(conn, deposit_id) -> Dict[str, Any]:
    await conn.execute("SET LOCAL lock_timeout = '3s'")
    row = await conn.fetchrow("SELECT * FROM bank_deposits WHERE id = $1 FOR UPDATE", deposit_id)
    if not row:
        raise LookupError("DEPOSIT_NOT_FOUND")
    return dict(row)


def _require(d: Dict[str, Any], *statuses: str) -> None:
    if d["status"] not in statuses:
        raise DepositError("INVALID_STATUS")


def _note(text: Optional[str], code: str = "JUSTIFICATION_REQUIRED") -> str:
    t = (text or "").strip()
    if len(t) < MIN_NOTE:
        raise DepositError(code)
    return t[:1000]


class DepositService:
    # ------------------------------------------------------------ reading
    @staticmethod
    async def destination_accounts(conn, entity_code: str) -> List[Dict[str, Any]]:
        """Collection accounts of the entity, TESORO's when it has none."""
        rows = await conn.fetch("""
            WITH own AS (
                SELECT * FROM entity_bank_accounts
                WHERE entity_code = $1 AND is_active AND accepts_collection)
            SELECT a.id, a.entity_code, a.bank_code, a.label, a.account_number, a.is_mock,
                   a.is_primary_collection
            FROM entity_bank_accounts a
            WHERE a.is_active AND a.accepts_collection
              AND a.entity_code = CASE WHEN EXISTS (SELECT 1 FROM own) THEN $1 ELSE 'TESORO' END
            ORDER BY a.is_primary_collection DESC, a.bank_code
        """, entity_code)
        from app.modules.payments.services.bank_account_service import mask_number
        out = []
        for r in rows:
            d = tc.to_public(dict(r))
            d["account_masked"] = mask_number(d.pop("account_number"))
            d["usable"] = not (r["is_mock"] and tc.is_production())
            out.append(d)
        return out

    @staticmethod
    async def carriers(conn, entity_code: str) -> List[Dict[str, Any]]:
        """Active agents of the entity who may carry the cash to the bank.

        Mirrors the INVALID_CARRIER check of ``create`` so the UI only offers
        people the API will accept.
        """
        rows = await conn.fetch("""
            SELECT DISTINCT u.id, u.full_name
            FROM users u
            JOIN agent_profiles ap ON ap.user_id = u.id AND ap.is_active
            JOIN entities e ON e.id = ap.entity_id
            WHERE u.status = 'active' AND e.code = $1
            ORDER BY u.full_name
            LIMIT 500
        """, entity_code)
        return [tc.to_public(dict(r)) for r in rows]

    @staticmethod
    async def eligible_sessions(conn, *, entity: Optional[str]) -> List[Dict[str, Any]]:
        """Booked sessions not in a live deposit (scoped)."""
        rows = await conn.fetch(f"""
            SELECT cs.id, cs.session_number, cs.entity_code, cs.kind, cs.business_date,
                   cs.booked_at, cs.is_historical, cs.counted_cash IS NOT NULL AS counted,
                   u.full_name AS agent_name, {SESSION_AMOUNT} AS amount
            FROM cash_sessions cs
            LEFT JOIN users u ON u.id = cs.agent_id
            WHERE cs.status = 'booked'
              AND ($1::text IS NULL OR cs.entity_code = $1)
              AND NOT EXISTS (SELECT 1 FROM bank_deposit_sessions bds
                              WHERE bds.session_id = cs.id AND bds.line_status = 'active')
            ORDER BY cs.entity_code, cs.booked_at
            LIMIT 500
        """, entity)
        return [tc.to_public(dict(r)) for r in rows if Decimal(r["amount"] or 0) > 0]

    @staticmethod
    async def list(conn, *, entity: Optional[str], status: Optional[str] = None,
                   q: Optional[str] = None, limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        if status and status not in STATUSES:
            raise DepositError("INVALID_STATUS")
        pattern = None
        if q and q.strip():
            esc = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{esc}%"
        cond = """($1::text IS NULL OR d.entity_code = $1)
              AND ($2::text IS NULL OR d.status = $2)
              AND ($3::text IS NULL OR d.reference ILIKE $3 OR d.slip_number ILIKE $3)"""
        total = await conn.fetchval(f"SELECT COUNT(*) FROM bank_deposits d WHERE {cond}",
                                    entity, status, pattern)
        rows = await conn.fetch(f"""
            SELECT d.id, d.reference, d.entity_code, COALESCE(e.name, d.entity_code) AS entity_name,
                   d.status, d.currency, d.expected_amount, d.confirmed_amount, d.sessions_count,
                   d.slip_number, d.slip_date, d.prepared_at, d.sent_at, d.confirmed_at,
                   d.confirmation_mode, a.bank_code, a.is_mock AS account_is_mock
            FROM bank_deposits d
            LEFT JOIN entities e ON e.code = d.entity_code
            LEFT JOIN entity_bank_accounts a ON a.id = d.destination_account_id
            WHERE {cond}
            ORDER BY CASE d.status WHEN 'discrepancy' THEN 0 WHEN 'prepared' THEN 1
                                   WHEN 'in_transit' THEN 2 ELSE 3 END, d.updated_at DESC
            LIMIT $4 OFFSET $5
        """, entity, status, pattern, limit, offset)
        return {"total": total, "items": [tc.to_public(dict(r)) for r in rows]}

    @staticmethod
    async def summary(conn, *, entity: Optional[str]) -> Dict[str, Any]:
        """KPI band in two scoped queries."""
        by = await conn.fetch("""
            SELECT status, COUNT(*) AS n, COALESCE(SUM(expected_amount), 0) AS amount
            FROM bank_deposits WHERE $1::text IS NULL OR entity_code = $1 GROUP BY status
        """, entity)
        pending = await conn.fetchrow(f"""
            SELECT COUNT(*) AS n, COALESCE(SUM({SESSION_AMOUNT}), 0) AS amount
            FROM cash_sessions cs
            WHERE cs.status = 'booked' AND ($1::text IS NULL OR cs.entity_code = $1)
              AND NOT EXISTS (SELECT 1 FROM bank_deposit_sessions bds
                              WHERE bds.session_id = cs.id AND bds.line_status = 'active')
        """, entity)
        out = {s: {"count": 0, "amount": 0.0} for s in STATUSES}
        for r in by:
            out[r["status"]] = {"count": int(r["n"]), "amount": float(r["amount"])}
        return {"by_status": out,
                "to_deposit": {"sessions": int(pending["n"]), "amount": float(pending["amount"])}}

    @staticmethod
    async def detail(conn, deposit_id: UUID, access: DepositAccess) -> Dict[str, Any]:
        from app.modules.payments.services.bank_account_service import mask_number
        row = await conn.fetchrow("""
            SELECT d.*, COALESCE(e.name, d.entity_code) AS entity_name,
                   a.bank_code, a.label AS account_label, a.account_number, a.is_mock AS account_is_mock,
                   pu.full_name AS prepared_by_name, cu.full_name AS carried_by_name,
                   su.full_name AS sent_by_name, fu.full_name AS confirmed_by_name,
                   ru.full_name AS resolved_by_name, ku.full_name AS cancelled_by_name
            FROM bank_deposits d
            LEFT JOIN entities e ON e.code = d.entity_code
            LEFT JOIN entity_bank_accounts a ON a.id = d.destination_account_id
            LEFT JOIN users pu ON pu.id = d.prepared_by
            LEFT JOIN users cu ON cu.id = d.carried_by
            LEFT JOIN users su ON su.id = d.sent_by
            LEFT JOIN users fu ON fu.id = d.confirmed_by
            LEFT JOIN users ru ON ru.id = d.resolved_by
            LEFT JOIN users ku ON ku.id = d.cancelled_by
            WHERE d.id = $1
        """, deposit_id)
        if not row or not access.can_read(row["entity_code"]):
            raise LookupError("DEPOSIT_NOT_FOUND")  # absent and not-yours look the same
        d = dict(row)
        d["account_masked"] = mask_number(d.pop("account_number", None))
        d["has_slip"] = bool(d.pop("slip_file_path", None))
        sessions = await conn.fetch("""
            SELECT cs.id, cs.session_number, cs.kind, cs.business_date, cs.booked_at,
                   cs.is_historical, bds.amount, u.full_name AS agent_name
            FROM bank_deposit_sessions bds
            JOIN cash_sessions cs ON cs.id = bds.session_id
            LEFT JOIN users u ON u.id = cs.agent_id
            WHERE bds.deposit_id = $1 AND bds.line_status = 'active'
            ORDER BY cs.booked_at
        """, deposit_id)
        events = await conn.fetch("""
            SELECT ev.action, ev.from_status, ev.to_status, ev.details, ev.created_at,
                   u.full_name AS actor_name
            FROM bank_deposit_events ev LEFT JOIN users u ON u.id = ev.actor_id
            WHERE ev.deposit_id = $1 ORDER BY ev.created_at, ev.id
        """, deposit_id)
        line = None
        if d.get("statement_line_id"):
            line = await conn.fetchrow("""
                SELECT id, value_date, amount, bank_reference, description
                FROM bank_statement_lines WHERE id = $1
            """, d["statement_line_id"])
        out = tc.to_public(d)
        out["sessions"] = [tc.to_public(dict(s)) for s in sessions]
        out["events"] = [{
            **tc.to_public({k: v for k, v in dict(e).items() if k != "details"}),
            "details": json.loads(e["details"]) if isinstance(e["details"], str) else (e["details"] or {}),
        } for e in events]
        out["statement_line"] = tc.to_public(dict(line)) if line else None
        out["permissions"] = DepositService.allowed_actions(d, access)
        return out

    @staticmethod
    def allowed_actions(d: Dict[str, Any], access: DepositAccess) -> List[str]:
        """Actions the UI may offer (every one is re-checked)."""
        s, uid = d["status"], access.user_id
        mine = access.can_read(d["entity_code"])
        third = uid not in cash_handlers(d)
        acts: List[str] = []
        if s == "prepared" and access.can_prepare and mine:
            acts.append("send")
        if s in ("prepared", "in_transit") and (access.can_prepare and mine or access.can_reconcile):
            acts.append("cancel")
        if s == "in_transit" and access.can_reconcile and third:
            acts.append("confirm_manual")
        if s == "discrepancy" and access.can_reconcile and third:
            acts.append("resolve")
        acts.append("slip_pdf")
        return acts

    # ------------------------------------------------------------ writing
    @staticmethod
    async def create(conn, access: DepositAccess, *, session_ids: List[UUID],
                     destination_account_id: UUID, carried_by: Optional[UUID] = None,
                     notes: Optional[str] = None) -> Dict[str, Any]:
        if not access.can_prepare:
            raise DepositError("FORBIDDEN")
        ids = sorted({UUID(str(s)) for s in session_ids}, key=str)
        if not ids:
            raise DepositError("NO_SESSIONS")
        if len(ids) > MAX_SESSIONS:
            raise DepositError("TOO_MANY_SESSIONS")
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '3s'")
            await conn.execute("SET LOCAL statement_timeout = '15s'")
            rows = await conn.fetch(f"""
                SELECT cs.id, cs.entity_code, cs.status, {SESSION_AMOUNT} AS amount
                FROM cash_sessions cs WHERE cs.id = ANY($1::uuid[])
                ORDER BY cs.id FOR UPDATE OF cs
            """, ids)
            if len(rows) != len(ids):
                raise DepositError("SESSION_NOT_FOUND")
            entities = {r["entity_code"] for r in rows}
            if len(entities) != 1:
                raise DepositError("SESSIONS_OF_SEVERAL_ENTITIES")
            entity = entities.pop()
            if not access.can_read(entity):
                raise DepositError("SESSION_NOT_FOUND")  # no enumeration of other entities
            if any(r["status"] != "booked" for r in rows):
                raise DepositError("SESSION_NOT_BOOKED")
            total = sum((Decimal(r["amount"] or 0) for r in rows), Decimal(0))
            if total <= 0:
                raise DepositError("NOTHING_TO_DEPOSIT")
            accounts = {UUID(a["id"]): a for a in await DepositService.destination_accounts(conn, entity)}
            account = accounts.get(UUID(str(destination_account_id)))
            if account is None:
                raise DepositError("INVALID_DESTINATION_ACCOUNT")
            if not account["usable"]:
                raise DepositError("MOCK_ACCOUNT_IN_PRODUCTION")
            carrier = UUID(str(carried_by)) if carried_by else access.user_id
            if carrier != access.user_id:
                ok = await conn.fetchval("""
                    SELECT 1 FROM users u JOIN agent_profiles ap ON ap.user_id = u.id AND ap.is_active
                    JOIN entities e ON e.id = ap.entity_id
                    WHERE u.id = $1 AND u.status = 'active' AND e.code = $2 LIMIT 1
                """, carrier, entity)
                if not ok:
                    raise DepositError("INVALID_CARRIER")
            reference = (f"DEP-{await tc.business_today(conn):%Y%m%d}-{entity[:8]}-"
                         f"{uuid.uuid4().hex[:6].upper()}")
            dep_id = await conn.fetchval("""
                INSERT INTO bank_deposits (reference, entity_code, destination_account_id,
                    expected_amount, sessions_count, carried_by, prepared_by, notes)
                VALUES ($1, $2::varchar, $3, $4, $5, $6, $7, $8) RETURNING id
            """, reference, entity, UUID(account["id"]), total, len(rows),
                carrier, access.user_id, (notes or "").strip()[:1000] or None)
            try:
                await conn.executemany("""
                    INSERT INTO bank_deposit_sessions (deposit_id, session_id, amount)
                    VALUES ($1, $2, $3)
                """, [(dep_id, r["id"], Decimal(r["amount"] or 0)) for r in rows])
            except asyncpg.UniqueViolationError:
                raise DepositError("SESSION_ALREADY_IN_DEPOSIT")
            await _event(conn, dep_id, "prepared", access.user_id, None, "prepared",
                         {"sessions": len(rows), "amount": str(total)})
        return {"id": str(dep_id), "reference": reference, "status": "prepared",
                "expected_amount": float(total), "sessions_count": len(rows)}

    @staticmethod
    async def send(conn, deposit_id: UUID, access: DepositAccess, *, slip_number: str,
                   slip_date: date, slip: bytes, slip_filename: str) -> Dict[str, Any]:
        number = (slip_number or "").strip()
        if len(number) < 3 or len(number) > 64:
            raise DepositError("SLIP_NUMBER_REQUIRED")
        mime = tc.sniff_document(slip, DepositError)
        digest = hashlib.sha256(slip).hexdigest()
        today = await tc.business_today(conn)
        # Pre-checks outside the transaction: the upload never holds a lock.
        d0 = await conn.fetchrow("""
            SELECT *, (prepared_at AT TIME ZONE 'Africa/Malabo')::date AS prepared_on
            FROM bank_deposits WHERE id = $1""", deposit_id)
        if not d0 or not access.can_read(d0["entity_code"]):
            raise LookupError("DEPOSIT_NOT_FOUND")
        if not access.can_prepare:
            raise DepositError("FORBIDDEN")
        _require(dict(d0), "prepared")
        if slip_date > today or slip_date < d0["prepared_on"] - timedelta(days=1):
            raise DepositError("INVALID_SLIP_DATE")
        path = await tc.upload_document(str(access.user_id), str(deposit_id), "deposit-slip",
                                        slip_filename, slip, mime, DepositError)
        try:
            async with conn.transaction():
                d = await _lock(conn, deposit_id)
                _require(d, "prepared")
                await conn.execute("""
                    UPDATE bank_deposits
                    SET status = 'in_transit', slip_number = $2, slip_date = $3, slip_file_path = $4,
                        slip_sha256 = $5, sent_by = $6, sent_at = now(), updated_at = now()
                    WHERE id = $1
                """, deposit_id, number, slip_date, path, digest, access.user_id)
                await _event(conn, deposit_id, "sent", access.user_id, "prepared", "in_transit",
                             {"slip_number": number, "slip_date": slip_date.isoformat(),
                              "slip_sha256": digest})
        except BaseException:
            await tc.delete_document(path)  # the deposit did not move: no orphan proof
            raise
        # The statement may already be imported: try to reconcile now.
        from app.modules.payments.services.bank_reconciliation_service import (
            BankReconciliationService,
        )
        matched = await BankReconciliationService.match_deposit(conn, deposit_id)
        return {"id": str(deposit_id), "status": "confirmed" if matched else "in_transit",
                "matched": bool(matched)}

    @staticmethod
    async def apply_bank_amount(conn, d: Dict[str, Any], *, amount: Decimal, mode: str,
                                actor: Optional[UUID], line_id: Optional[UUID],
                                note: Optional[str]) -> str:
        """Inside the caller's transaction, deposit locked: record what the
        bank credited. Same amount → confirmed (+ payments deposited), else
        discrepancy (alert). Returns the new status."""
        _require(d, "in_transit")
        new = "confirmed" if Decimal(amount) == Decimal(d["expected_amount"]) else "discrepancy"
        await conn.execute("""
            UPDATE bank_deposits
            SET status = $2, confirmation_mode = $3, confirmed_amount = $4, statement_line_id = $5,
                confirmed_by = $6, confirmed_at = now(), confirmation_note = $7, updated_at = now()
            WHERE id = $1
        """, d["id"], new, mode, Decimal(amount), line_id, actor, note)
        await _event(conn, d["id"], "confirmed" if new == "confirmed" else "discrepancy",
                     actor, "in_transit", new,
                     {"mode": mode, "amount": str(amount), "expected": str(d["expected_amount"])})
        if new == "confirmed":
            await DepositService._mark_deposited(conn, d["id"])
        return new

    @staticmethod
    async def confirm_manual(conn, deposit_id: UUID, access: DepositAccess, *,
                             amount: Decimal, note: str) -> Dict[str, Any]:
        if not access.can_reconcile:
            raise DepositError("FORBIDDEN")
        note = _note(note)
        if Decimal(amount) <= 0:
            raise DepositError("INVALID_AMOUNT")
        async with conn.transaction():
            d = await _lock(conn, deposit_id)
            if access.user_id in cash_handlers(d):
                raise DepositError("FOUR_EYES")
            new = await DepositService.apply_bank_amount(
                conn, d, amount=Decimal(amount), mode="manual", actor=access.user_id,
                line_id=None, note=note)
        if new == "discrepancy":
            await DepositService._notify_discrepancy(conn, {**d, "confirmed_amount": amount})
        return {"id": str(deposit_id), "status": new}

    @staticmethod
    async def resolve(conn, deposit_id: UUID, access: DepositAccess, note: str) -> Dict[str, Any]:
        """Accept a discrepancy with a justification: the bank amount stays
        recorded, the payments become deposited."""
        if not access.can_reconcile:
            raise DepositError("FORBIDDEN")
        note = _note(note)
        async with conn.transaction():
            d = await _lock(conn, deposit_id)
            _require(d, "discrepancy")
            if access.user_id in cash_handlers(d):
                raise DepositError("FOUR_EYES")
            await conn.execute("""
                UPDATE bank_deposits
                SET status = 'confirmed', resolved_by = $2, resolved_at = now(),
                    resolution_note = $3, updated_at = now()
                WHERE id = $1
            """, deposit_id, access.user_id, note)
            await _event(conn, deposit_id, "resolved", access.user_id, "discrepancy", "confirmed",
                         {"note": note, "expected": str(d["expected_amount"]),
                          "confirmed": str(d["confirmed_amount"])})
            await DepositService._mark_deposited(conn, deposit_id)
        return {"id": str(deposit_id), "status": "confirmed"}

    @staticmethod
    async def cancel(conn, deposit_id: UUID, access: DepositAccess, reason: str) -> Dict[str, Any]:
        reason = _note(reason, "REASON_REQUIRED")
        async with conn.transaction():
            d = await _lock(conn, deposit_id)
            if not access.can_read(d["entity_code"]):
                raise LookupError("DEPOSIT_NOT_FOUND")
            if not (access.can_reconcile or access.can_prepare):
                raise DepositError("FORBIDDEN")
            _require(d, "prepared", "in_transit")
            await conn.execute(
                "UPDATE bank_deposit_sessions SET line_status = 'released' "
                "WHERE deposit_id = $1 AND line_status = 'active'", deposit_id)
            await conn.execute("""
                UPDATE bank_deposits
                SET status = 'cancelled', cancelled_by = $2, cancelled_at = now(),
                    cancel_reason = $3, updated_at = now()
                WHERE id = $1
            """, deposit_id, access.user_id, reason)
            await _event(conn, deposit_id, "cancelled", access.user_id, d["status"], "cancelled",
                         {"reason": reason})
        return {"id": str(deposit_id), "status": "cancelled"}

    @staticmethod
    async def _mark_deposited(conn, deposit_id) -> int:
        res = await conn.execute("""
            UPDATE service_payments sp SET accounting_status = 'deposited', updated_at = now()
            FROM cash_session_payments csp
            JOIN bank_deposit_sessions bds ON bds.session_id = csp.session_id
            WHERE bds.deposit_id = $1 AND bds.line_status = 'active'
              AND csp.entry_type = 'collection' AND csp.payment_id = sp.id
              AND sp.accounting_status = 'booked'
        """, deposit_id)
        try:
            return int(str(res).split()[-1])
        except (ValueError, IndexError):
            return 0

    # ------------------------------------------------------------ documents
    @staticmethod
    async def slip_url(conn, deposit_id: UUID, access: DepositAccess) -> Optional[str]:
        row = await conn.fetchrow(
            "SELECT entity_code, slip_file_path FROM bank_deposits WHERE id = $1", deposit_id)
        if not row or not access.can_read(row["entity_code"]):
            raise LookupError("DEPOSIT_NOT_FOUND")
        if not row["slip_file_path"]:
            raise DepositError("NO_SLIP")
        url = await tc.signed_url(row["slip_file_path"])
        if not url:
            raise DepositError("STORAGE_UNAVAILABLE")
        return url

    # ------------------------------------------------------------ jobs
    @staticmethod
    async def overdue_alerts(conn, today: Optional[date] = None) -> int:
        """Booked cash (real counts, not historical) not in a deposit after
        N business days: one alert per entity per day to its preparers."""
        today = today or await tc.business_today(conn)
        days = await tc.rule_int(conn, "DEPOSIT_MAX_BUSINESS_DAYS", 2)
        rows = await conn.fetch(f"""
            SELECT cs.entity_code, (cs.booked_at AT TIME ZONE 'Africa/Malabo')::date AS booked_on, {SESSION_AMOUNT} AS amount
            FROM cash_sessions cs
            WHERE cs.status = 'booked' AND NOT cs.is_historical AND cs.booked_at IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM bank_deposit_sessions bds
                              WHERE bds.session_id = cs.id AND bds.line_status = 'active')
        """)
        late: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            if tc.business_days_between(r["booked_on"], today) <= days:
                continue
            e = late.setdefault(r["entity_code"], {"sessions": 0, "amount": Decimal(0)})
            e["sessions"] += 1
            e["amount"] += Decimal(r["amount"] or 0)
        sent = 0
        for entity, agg in late.items():
            if agg["amount"] <= 0 or not await tc.alert_once(conn, "deposit_overdue", entity, today):
                continue
            try:
                from app.core.events import EventType
                users = await tc.recipients(conn, "cash_remittance.validate", entity_code=entity)
                sent += tc.publish(EventType.DEPOSIT_OVERDUE, users, {
                    "entity": entity, "sessions": agg["sessions"],
                    "amount": tc.money(agg["amount"]), "days": days})
            except Exception as e:
                logger.error("Deposit overdue alert failed for {}: {}", entity, e)
        return sent

    @staticmethod
    async def _notify_discrepancy(conn, d: Dict[str, Any]) -> int:
        try:
            from app.core.events import EventType
            users = await tc.recipients(conn, "treasury.reconcile")
            return tc.publish(EventType.DEPOSIT_DISCREPANCY, users, {
                "reference": d["reference"], "entity": d["entity_code"],
                "expected": tc.money(d["expected_amount"]),
                "confirmed": tc.money(d.get("confirmed_amount"))})
        except Exception as e:
            logger.error("Deposit discrepancy notification failed: {}", e)
            return 0
