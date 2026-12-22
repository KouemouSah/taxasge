"""Phase F4 — bank statements (MT940 / CAMT.053) and reconciliation.

Import: one file may hold several statements; each one is balance-checked
by the parser, mapped to a known collection account, stored with its
original file (sha256), and a movement is never imported twice.

Automatic matching (only when unambiguous):
  credit ↔ gateway notification  same bank, reference, exact amount
  credit ↔ deposit in transit    same account, exact amount, slip date in
                                 [value date - window, value date + 1];
                                 the slip number in the text decides between
                                 several candidates, else nothing is matched
  debit  ↔ executed reversement  debtor = account entity, exact amount, and
                                 the transfer reference in the text, or a
                                 single candidate with that amount and date
Everything else waits in a manual queue where every action is justified.
A matched line is never unmatched (dispute instead).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional
from uuid import UUID

import asyncpg
from loguru import logger

from app.modules.payments.services import treasury_common as tc
from app.modules.payments.services.deposit_service import DepositError, DepositService

MAX_FILE_BYTES = 5 * 1024 * 1024
MIN_NOTE = 10
LINE_STATUSES = ("unmatched", "matched", "ignored", "disputed")
MATCH_TYPES = ("deposit", "gateway", "reversement")
PERMS = ("treasury.view_all", "treasury.reconcile", "treasury.import_statement")


class ReconciliationError(ValueError):
    """str(e) is a stable code the API maps to an HTTP status."""


@dataclass(frozen=True)
class ReconciliationAccess:
    user_id: UUID
    can_view: bool
    can_reconcile: bool
    can_import: bool


async def resolve_access(conn, user_id) -> ReconciliationAccess:
    f = await tc.user_flags(conn, user_id, PERMS)
    return ReconciliationAccess(
        user_id=UUID(str(user_id)),
        can_view=f["treasury.view_all"] or f["treasury.reconcile"],
        can_reconcile=f["treasury.reconcile"],
        can_import=f["treasury.import_statement"],
    )


def _norm(value: Optional[str]) -> str:
    return "".join(ch for ch in (value or "").upper() if ch.isalnum())


def _text(line: Dict[str, Any]) -> str:
    """Searchable text of a line (references + description), normalised."""
    return _norm(" ".join(str(line.get(k) or "") for k in
                          ("bank_reference", "customer_reference", "description")))


def _note(text: Optional[str]) -> str:
    t = (text or "").strip()
    if len(t) < MIN_NOTE:
        raise ReconciliationError("JUSTIFICATION_REQUIRED")
    return t[:1000]


class BankReconciliationService:
    # ------------------------------------------------------------ import
    @staticmethod
    async def _account_for(conn, number: str) -> Dict[str, Any]:
        """Known collection account of a statement. MT940 :25: may carry a
        bank prefix ('BIC/ACCOUNT'): an exact match wins, then a suffix
        match on the account number (≥ 6 characters); ambiguity is refused."""
        target = _norm(number)
        if not target:
            raise ReconciliationError("ACCOUNT_UNKNOWN")
        rows = [dict(r) for r in await conn.fetch("""
            SELECT id, entity_code, bank_code, account_number, iban, is_mock, is_active
            FROM entity_bank_accounts WHERE is_active
        """)]
        exact = [r for r in rows if target in (_norm(r["account_number"]), _norm(r["iban"]))]
        found = exact or [r for r in rows if len(_norm(r["account_number"])) >= 6
                          and target.endswith(_norm(r["account_number"]))]
        if not found:
            raise ReconciliationError("ACCOUNT_UNKNOWN")
        if len(found) > 1:
            raise ReconciliationError("ACCOUNT_AMBIGUOUS")
        if found[0]["is_mock"] and tc.is_production():
            raise ReconciliationError("MOCK_ACCOUNT_IN_PRODUCTION")
        return found[0]

    @staticmethod
    async def import_file(conn, access: ReconciliationAccess, *, content: bytes,
                          filename: str) -> Dict[str, Any]:
        from app.modules.payments.services.statements import StatementError, parse_statement

        if not access.can_import:
            raise ReconciliationError("FORBIDDEN")
        if not content:
            raise ReconciliationError("EMPTY")
        if len(content) > MAX_FILE_BYTES:
            raise ReconciliationError("FILE_TOO_LARGE")
        try:
            statements = parse_statement(content)
        except StatementError as e:
            raise ReconciliationError(f"STATEMENT_{e}")
        if not statements:
            raise ReconciliationError("STATEMENT_EMPTY")
        digest = hashlib.sha256(content).hexdigest()
        mapped = []
        for st in statements:
            if st.currency != "XAF":
                raise ReconciliationError("CURRENCY_NOT_SUPPORTED")
            mapped.append((st, await BankReconciliationService._account_for(conn, st.account_number)))
        already = await conn.fetchval(
            "SELECT 1 FROM bank_statements WHERE file_sha256 = $1 LIMIT 1", digest)
        if already:
            raise ReconciliationError("STATEMENT_ALREADY_IMPORTED")

        mime = "application/xml" if statements[0].format == "camt053" else "text/plain"
        path = await tc.upload_document(str(access.user_id), digest[:32], "bank-statement",
                                        filename, content, mime, ReconciliationError)
        created: List[Dict[str, Any]] = []
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '3s'")
                await conn.execute("SET LOCAL statement_timeout = '30s'")
                for st, account in mapped:
                    prev = await conn.fetchval("""
                        SELECT closing_balance FROM bank_statements
                        WHERE account_id = $1 AND closing_date <= $2
                        ORDER BY closing_date DESC, imported_at DESC LIMIT 1
                    """, account["id"], st.opening_date)
                    continuity = None if prev is None else Decimal(prev) == st.opening_balance
                    sid = await conn.fetchval("""
                        INSERT INTO bank_statements (account_id, format, statement_ref, currency,
                            opening_balance, opening_date, closing_balance, closing_date, lines_count,
                            continuity_ok, file_sha256, file_path, imported_by)
                        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) RETURNING id
                    """, account["id"], st.format, st.statement_id[:128], st.currency,
                        st.opening_balance, st.opening_date, st.closing_balance, st.closing_date,
                        len(st.lines), continuity, digest, path, access.user_id)
                    if st.lines:
                        await conn.executemany("""
                            INSERT INTO bank_statement_lines (statement_id, account_id, sequence,
                                value_date, booking_date, amount, currency, bank_reference,
                                customer_reference, description, transaction_code, raw)
                            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb)
                        """, [(sid, account["id"], ln.sequence, ln.value_date, ln.booking_date,
                               ln.amount, ln.currency, ln.bank_reference, ln.customer_reference,
                               ln.description, ln.transaction_code,
                               json.dumps(ln.raw or {}, default=str))
                              for ln in st.lines if ln.amount != 0])
                    created.append({"id": str(sid), "account_id": str(account["id"]),
                                    "bank_code": account["bank_code"], "statement_ref": st.statement_id,
                                    "lines": len(st.lines), "continuity_ok": continuity,
                                    "opening_date": st.opening_date.isoformat(),
                                    "closing_date": st.closing_date.isoformat()})
        except asyncpg.UniqueViolationError as e:
            await tc.delete_document(path)
            name = getattr(e, "constraint_name", "") or ""
            raise ReconciliationError("LINES_ALREADY_IMPORTED" if "movement" in name
                                      else "STATEMENT_ALREADY_IMPORTED")
        except BaseException:
            await tc.delete_document(path)
            raise
        matched = 0
        for account_id in {c["account_id"] for c in created}:
            matched += await BankReconciliationService.auto_match_account(conn, UUID(account_id))
        return {"statements": created, "lines": sum(c["lines"] for c in created),
                "auto_matched": matched}

    # ------------------------------------------------------------ matching
    @staticmethod
    async def _lock_line(conn, line_id) -> Dict[str, Any]:
        await conn.execute("SET LOCAL lock_timeout = '3s'")
        row = await conn.fetchrow("""
            SELECT l.*, a.bank_code, a.entity_code AS account_entity
            FROM bank_statement_lines l JOIN entity_bank_accounts a ON a.id = l.account_id
            WHERE l.id = $1 FOR UPDATE OF l
        """, line_id)
        if not row:
            raise LookupError("LINE_NOT_FOUND")
        return dict(row)

    @staticmethod
    async def _set_match(conn, line_id, match_type: str, target: UUID, actor: Optional[UUID],
                         note: Optional[str]) -> None:
        col = {"deposit": "deposit_id", "gateway": "bank_transaction_id",
               "reversement": "reversement_batch_id"}[match_type]
        await conn.execute(f"""
            UPDATE bank_statement_lines
            SET match_status = 'matched', match_type = $2, {col} = $3,
                matched_by = $4, matched_at = now(), note = $5
            WHERE id = $1
        """, line_id, match_type, target, actor, note)

    @staticmethod
    async def candidates(conn, line_id: UUID) -> Dict[str, List[Dict[str, Any]]]:
        """Possible targets of a line (manual queue and auto-matching)."""
        line = await conn.fetchrow("""
            SELECT l.*, a.bank_code, a.entity_code AS account_entity
            FROM bank_statement_lines l JOIN entity_bank_accounts a ON a.id = l.account_id
            WHERE l.id = $1
        """, line_id)
        if not line:
            raise LookupError("LINE_NOT_FOUND")
        return await BankReconciliationService._candidates(conn, dict(line))

    @staticmethod
    async def _candidates(conn, line: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
        out: Dict[str, List[Dict[str, Any]]] = {"deposit": [], "gateway": [], "reversement": []}
        amount = Decimal(line["amount"])
        if amount > 0:
            window = await tc.rule_int(conn, "DEPOSIT_MATCH_WINDOW_DAYS", 4)
            out["deposit"] = [tc.to_public(dict(r)) for r in await conn.fetch("""
                SELECT d.id, d.reference, d.entity_code, d.expected_amount, d.slip_number, d.slip_date
                FROM bank_deposits d
                WHERE d.status = 'in_transit' AND d.destination_account_id = $1
                  AND d.slip_date BETWEEN $2::date - make_interval(days => $3) AND $2::date + 1
                ORDER BY abs(d.expected_amount - $4), d.slip_date DESC LIMIT 20
            """, line["account_id"], line["value_date"], window, amount)]
            refs = [r for r in (line.get("bank_reference"), line.get("customer_reference")) if r]
            out["gateway"] = [tc.to_public(dict(r)) for r in await conn.fetch("""
                SELECT bt.id, bt.bank_reference, bt.amount, bt.bank_transaction_date, bt.service_payment_id
                FROM bank_transactions bt
                WHERE bt.bank_code = $1
                  AND (bt.bank_reference = ANY($2::text[]) OR bt.amount = $3)
                  AND NOT EXISTS (SELECT 1 FROM bank_statement_lines x
                                  WHERE x.bank_transaction_id = bt.id AND x.match_status = 'matched')
                ORDER BY (bt.bank_reference = ANY($2::text[])) DESC, bt.bank_transaction_date DESC
                LIMIT 20
            """, line["bank_code"], refs, amount)]
        else:
            out["reversement"] = [tc.to_public(dict(r)) for r in await conn.fetch("""
                SELECT b.id, b.reference, b.beneficiary_entity_code, b.total_amount,
                       b.transfer_reference, b.value_date, b.status
                FROM reversement_batches b
                WHERE b.status IN ('executed', 'confirmed') AND b.debtor_entity_code = $1
                  AND (b.source_account_id IS NULL OR b.source_account_id = $2)
                  AND NOT EXISTS (SELECT 1 FROM bank_statement_lines x
                                  WHERE x.reversement_batch_id = b.id AND x.match_status = 'matched')
                ORDER BY abs(b.total_amount - $3), b.value_date DESC LIMIT 20
            """, line["account_entity"], line["account_id"], -amount)]
        return out

    @staticmethod
    def _pick(line: Dict[str, Any], cands: Dict[str, List[Dict[str, Any]]]):
        """(type, target id) when exactly one candidate is certain, else None."""
        amount = float(line["amount"])
        text = _text(line)
        refs = {r for r in (line.get("bank_reference"), line.get("customer_reference")) if r}
        if amount > 0:
            gw = [g for g in cands["gateway"] if g["bank_reference"] in refs and g["amount"] == amount]
            if len(gw) == 1:
                return "gateway", gw[0]["id"]
            deps = [d for d in cands["deposit"] if d["expected_amount"] == amount]
            by_slip = [d for d in deps if d.get("slip_number") and _norm(d["slip_number"]) in text]
            if len(by_slip) == 1:
                return "deposit", by_slip[0]["id"]
            if len(deps) == 1 and not by_slip:
                return "deposit", deps[0]["id"]
            return None
        revs = [r for r in cands["reversement"] if r["total_amount"] == -amount]
        by_ref = [r for r in revs if r.get("transfer_reference") and _norm(r["transfer_reference"]) in text]
        if len(by_ref) == 1:
            return "reversement", by_ref[0]["id"]
        same_day = [r for r in revs if r.get("value_date") == line["value_date"].isoformat()]
        if not by_ref and len(same_day) == 1:
            return "reversement", same_day[0]["id"]
        return None

    @staticmethod
    async def _apply(conn, line: Dict[str, Any], match_type: str, target: UUID,
                     actor: Optional[UUID], note: Optional[str]) -> Optional[str]:
        """Inside a transaction, line locked and unmatched. Returns the
        deposit status for a deposit match (confirmed | discrepancy)."""
        await BankReconciliationService._set_match(conn, line["id"], match_type, target, actor, note)
        if match_type != "deposit":
            return None
        await conn.execute("SET LOCAL lock_timeout = '3s'")
        d = await conn.fetchrow("SELECT * FROM bank_deposits WHERE id = $1 FOR UPDATE", target)
        if not d or d["status"] != "in_transit" or d["destination_account_id"] != line["account_id"]:
            raise ReconciliationError("INVALID_TARGET")
        # Four eyes: the people who handled the cash never confirm it, neither
        # by matching a line themselves nor through a statement they imported
        # (a forged file would otherwise confirm their own deposit). Such a
        # line stays in the manual queue for a third person.
        handlers = {d["prepared_by"], d["carried_by"], d.get("sent_by")} - {None}
        if actor is not None and actor in handlers:
            raise DepositError("FOUR_EYES")
        if actor is None:
            importer = await conn.fetchval(
                "SELECT imported_by FROM bank_statements WHERE id = $1", line["statement_id"])
            if importer is None or importer in handlers:
                raise DepositError("FOUR_EYES")
        return await DepositService.apply_bank_amount(
            conn, dict(d), amount=Decimal(line["amount"]), mode="statement", actor=actor,
            line_id=line["id"], note=note)

    @staticmethod
    async def _auto_one(conn, line_id) -> bool:
        try:
            async with conn.transaction():
                line = await BankReconciliationService._lock_line(conn, line_id)
                if line["match_status"] != "unmatched":
                    return False
                pick = BankReconciliationService._pick(
                    line, await BankReconciliationService._candidates(conn, line))
                if not pick:
                    return False
                await BankReconciliationService._apply(conn, line, pick[0], UUID(pick[1]), None, None)
                return True
        except (asyncpg.UniqueViolationError, ReconciliationError, DepositError) as e:
            # Raced by another matcher or target moved: stays in the queue.
            logger.info("Auto-match skipped for line {}: {}", line_id, e)
            return False

    @staticmethod
    async def auto_match_account(conn, account_id: UUID, limit: int = 2000) -> int:
        ids = [r["id"] for r in await conn.fetch("""
            SELECT id FROM bank_statement_lines
            WHERE account_id = $1 AND match_status = 'unmatched'
            ORDER BY value_date, sequence LIMIT $2
        """, account_id, limit)]
        return sum([1 for i in ids if await BankReconciliationService._auto_one(conn, i)])

    @staticmethod
    async def match_deposit(conn, deposit_id: UUID) -> bool:
        """A deposit just went in transit: try only the unmatched credits of
        its account with the same amount inside the matching window (the
        statement may have been imported before the slip was entered).
        Bounded work in the request, whatever the size of the queue."""
        d = await conn.fetchrow("""
            SELECT destination_account_id, expected_amount, slip_date
            FROM bank_deposits WHERE id = $1 AND status = 'in_transit'
        """, deposit_id)
        if not d or not d["slip_date"]:
            return False
        window = await tc.rule_int(conn, "DEPOSIT_MATCH_WINDOW_DAYS", 4)
        ids = [r["id"] for r in await conn.fetch("""
            SELECT id FROM bank_statement_lines
            WHERE account_id = $1 AND match_status = 'unmatched' AND amount = $2
              AND value_date BETWEEN $3::date - 1 AND $3::date + make_interval(days => $4)
            ORDER BY value_date, sequence LIMIT 20
        """, d["destination_account_id"], d["expected_amount"], d["slip_date"], window)]
        for line_id in ids:
            await BankReconciliationService._auto_one(conn, line_id)
        return bool(await conn.fetchval(
            "SELECT 1 FROM bank_statement_lines WHERE deposit_id = $1 AND match_status = 'matched'",
            deposit_id))

    # ------------------------------------------------------------ manual queue
    @staticmethod
    async def match(conn, line_id: UUID, access: ReconciliationAccess, *, match_type: str,
                    target_id: UUID, note: str) -> Dict[str, Any]:
        if not access.can_reconcile:
            raise ReconciliationError("FORBIDDEN")
        if match_type not in MATCH_TYPES:
            raise ReconciliationError("INVALID_MATCH_TYPE")
        note = _note(note)
        target_id = UUID(str(target_id))
        deposit_status = None
        try:
            async with conn.transaction():
                line = await BankReconciliationService._lock_line(conn, line_id)
                if line["match_status"] != "unmatched":
                    raise ReconciliationError("LINE_NOT_UNMATCHED")
                cands = await BankReconciliationService._candidates(conn, line)
                found = next((c for c in cands[match_type] if c["id"] == str(target_id)), None)
                if found is None:
                    raise ReconciliationError("INVALID_TARGET")
                amount = float(line["amount"])
                if match_type == "gateway" and found["amount"] != amount:
                    raise ReconciliationError("AMOUNT_MISMATCH")
                if match_type == "reversement" and found["total_amount"] != -amount:
                    raise ReconciliationError("AMOUNT_MISMATCH")
                deposit_status = await BankReconciliationService._apply(
                    conn, line, match_type, target_id, access.user_id, note)
        except asyncpg.UniqueViolationError:
            raise ReconciliationError("TARGET_ALREADY_MATCHED")
        if deposit_status == "discrepancy":
            d = await conn.fetchrow("SELECT * FROM bank_deposits WHERE id = $1", target_id)
            await DepositService._notify_discrepancy(conn, dict(d))
        return {"id": str(line_id), "match_status": "matched", "match_type": match_type,
                "deposit_status": deposit_status}

    @staticmethod
    async def set_status(conn, line_id: UUID, access: ReconciliationAccess, *, status: str,
                         note: str) -> Dict[str, Any]:
        """ignored (bank fees, interest… out of scope) or disputed."""
        if not access.can_reconcile:
            raise ReconciliationError("FORBIDDEN")
        if status not in ("ignored", "disputed"):
            raise ReconciliationError("INVALID_STATUS")
        note = _note(note)
        async with conn.transaction():
            line = await BankReconciliationService._lock_line(conn, line_id)
            allowed = ("unmatched",) if status == "ignored" else ("unmatched", "matched")
            if line["match_status"] not in allowed:
                raise ReconciliationError("LINE_NOT_UNMATCHED")
            await conn.execute("""
                UPDATE bank_statement_lines
                SET match_status = $2::varchar,
                    match_type = CASE WHEN $2::varchar = 'disputed' THEN NULL ELSE match_type END,
                    matched_by = $3, matched_at = now(),
                    note = $4
                WHERE id = $1
            """, line_id, status, access.user_id, note)
        return {"id": str(line_id), "match_status": status}

    # ------------------------------------------------------------ reading
    @staticmethod
    async def list_lines(conn, *, status: Optional[str] = "unmatched", account_id: Optional[UUID] = None,
                         direction: Optional[str] = None, q: Optional[str] = None,
                         limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        if status and status not in LINE_STATUSES:
            raise ReconciliationError("INVALID_STATUS")
        if direction not in (None, "credit", "debit"):
            raise ReconciliationError("INVALID_DIRECTION")
        pattern = None
        if q and q.strip():
            esc = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{esc}%"
        cond = """($1::text IS NULL OR l.match_status = $1)
              AND ($2::uuid IS NULL OR l.account_id = $2)
              AND ($3::text IS NULL OR ($3 = 'credit' AND l.amount > 0) OR ($3 = 'debit' AND l.amount < 0))
              AND ($4::text IS NULL OR l.description ILIKE $4 OR l.bank_reference ILIKE $4
                   OR l.customer_reference ILIKE $4)"""
        total = await conn.fetchval(f"SELECT COUNT(*) FROM bank_statement_lines l WHERE {cond}",
                                    status, account_id, direction, pattern)
        rows = await conn.fetch(f"""
            SELECT l.id, l.statement_id, l.account_id, a.bank_code, a.entity_code, l.value_date,
                   l.amount, l.currency, l.bank_reference, l.customer_reference, l.description,
                   l.match_status, l.match_type, l.deposit_id, l.bank_transaction_id,
                   l.reversement_batch_id, l.matched_at, l.note, u.full_name AS matched_by_name,
                   ((NOW() AT TIME ZONE 'Africa/Malabo')::date - l.value_date) AS age_days
            FROM bank_statement_lines l
            JOIN entity_bank_accounts a ON a.id = l.account_id
            LEFT JOIN users u ON u.id = l.matched_by
            WHERE {cond}
            ORDER BY l.value_date, l.sequence
            LIMIT $5 OFFSET $6
        """, status, account_id, direction, pattern, limit, offset)
        return {"total": total, "items": [tc.to_public(dict(r)) for r in rows]}

    @staticmethod
    async def list_statements(conn, *, account_id: Optional[UUID] = None,
                              limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        total = await conn.fetchval(
            "SELECT COUNT(*) FROM bank_statements WHERE $1::uuid IS NULL OR account_id = $1", account_id)
        rows = await conn.fetch("""
            SELECT s.id, s.account_id, a.bank_code, a.entity_code, s.format, s.statement_ref,
                   s.opening_balance, s.opening_date, s.closing_balance, s.closing_date,
                   s.lines_count, s.continuity_ok, s.imported_at, u.full_name AS imported_by_name,
                   (SELECT COUNT(*) FROM bank_statement_lines l
                    WHERE l.statement_id = s.id AND l.match_status = 'unmatched') AS unmatched
            FROM bank_statements s
            JOIN entity_bank_accounts a ON a.id = s.account_id
            LEFT JOIN users u ON u.id = s.imported_by
            WHERE $1::uuid IS NULL OR s.account_id = $1
            ORDER BY s.closing_date DESC, s.imported_at DESC
            LIMIT $2 OFFSET $3
        """, account_id, limit, offset)
        return {"total": total, "items": [tc.to_public(dict(r)) for r in rows]}

    @staticmethod
    async def accounts(conn) -> List[Dict[str, Any]]:
        from app.modules.payments.services.bank_account_service import mask_number
        rows = await conn.fetch("""
            SELECT a.id, a.entity_code, a.bank_code, a.label, a.account_number, a.is_mock,
                   (SELECT MAX(closing_date) FROM bank_statements s WHERE s.account_id = a.id) AS last_statement
            FROM entity_bank_accounts a
            WHERE a.is_active AND a.accepts_collection
            ORDER BY a.entity_code, a.bank_code
        """)
        out = []
        for r in rows:
            d = tc.to_public(dict(r))
            d["account_masked"] = mask_number(d.pop("account_number"))
            out.append(d)
        return out

    @staticmethod
    async def summary(conn) -> Dict[str, Any]:
        days = await tc.rule_int(conn, "RECONCILIATION_MAX_DAYS", 7)
        row = await conn.fetchrow("""
            SELECT
              COUNT(*) FILTER (WHERE match_status = 'unmatched') AS unmatched,
              COUNT(*) FILTER (WHERE match_status = 'unmatched' AND value_date < (NOW() AT TIME ZONE 'Africa/Malabo')::date - $1::int) AS overdue,
              COALESCE(SUM(amount) FILTER (WHERE match_status = 'unmatched' AND amount > 0), 0) AS unmatched_credits,
              COALESCE(SUM(-amount) FILTER (WHERE match_status = 'unmatched' AND amount < 0), 0) AS unmatched_debits,
              COUNT(*) FILTER (WHERE match_status = 'disputed') AS disputed
            FROM bank_statement_lines
        """, days)
        dep = await conn.fetchrow("""
            SELECT COUNT(*) FILTER (WHERE status = 'in_transit') AS in_transit,
                   COUNT(*) FILTER (WHERE status = 'discrepancy') AS discrepancy
            FROM bank_deposits
        """)
        return {**{k: (float(v) if isinstance(v, Decimal) else int(v)) for k, v in dict(row).items()},
                "deposits_in_transit": int(dep["in_transit"]),
                "deposits_discrepancy": int(dep["discrepancy"]), "max_days": days}

    # ------------------------------------------------------------ jobs
    @staticmethod
    async def backlog_alert(conn, today: Optional[date] = None) -> int:
        """Old unmatched lines + unconfirmed deposits: one digest a day."""
        today = today or await tc.business_today(conn)
        days = await tc.rule_int(conn, "RECONCILIATION_MAX_DAYS", 7)
        confirm_days = await tc.rule_int(conn, "DEPOSIT_CONFIRM_DAYS", 5)
        lines = await conn.fetchval("""
            SELECT COUNT(*) FROM bank_statement_lines
            WHERE match_status = 'unmatched' AND value_date < $1::date - $2::int
        """, today, days)
        deposits = await conn.fetchval("""
            SELECT COUNT(*) FROM bank_deposits
            WHERE status = 'in_transit' AND sent_at < $1::timestamptz
        """, datetime.combine(today - timedelta(days=confirm_days), datetime.min.time(),
                              tzinfo=timezone.utc))
        if not (lines or deposits) or not await tc.alert_once(conn, "reconciliation_backlog", "all", today):
            return 0
        try:
            from app.core.events import EventType
            users = await tc.recipients(conn, "treasury.reconcile")
            return tc.publish(EventType.RECONCILIATION_BACKLOG, users, {
                "lines": int(lines), "deposits": int(deposits), "days": days})
        except Exception as e:
            logger.error("Reconciliation backlog alert failed: {}", e)
            return 0

