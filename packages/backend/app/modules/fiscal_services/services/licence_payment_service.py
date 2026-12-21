"""Licence payment — guichet unique (phase L2) and instalment plans (phase L3).

L2 — ONE payment per licence payment action
    The citizen pays once at the COLLECTOR entity (TESORO by default,
    fiscal_config_rules config_type='payment_collection'). The payment is
    split by BENEFICIARY in `payment_allocations` (one row per obligation:
    beneficiary entity = payment validator of the obligation fee_type in
    v_obligation_routing, fallback TESORO). Completion is driven by the
    allocations: `license_obligations.amount_paid` grows, and an obligation
    becomes 'paid' (then routed to its ministry) only when fully covered.

L3 — instalment plans
    Eligibility, maximum count and frequency come from service_bundles
    (installment_eligible / max_installments / installment_frequency). The
    last due date must not exceed the licence deadline. Equal XAF-integer
    tranches, the last one takes the remainder. Plan obligations are
    'selected' (no payment_id) until fully covered; each tranche is split
    over them pro rata of what is still due. Tranches are paid in order.

Every write runs in the caller's transaction and follows the canonical lock
order (commercial_licenses FOR UPDATE → service_requests INSERT →
license_obligations UPDATE → service_payments INSERT).
"""

from __future__ import annotations

import calendar
import json
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal
from typing import Any, Dict, Iterable, List, Optional, Tuple
from uuid import UUID

import asyncpg

from app.config import settings as app_settings
from app.modules.fiscal_services.models.licenses import SETTLED_LICENSE_STATUSES
from app.modules.fiscal_services.repositories.license_repository import (
    LicenseRepository,
)

logger = logging.getLogger(__name__)

# Routing refusals (F6b) the payer can act on: surfaced with their own code.
ROUTING_ERRORS = ("METHOD_NOT_AVAILABLE", "PROVIDER_REQUIRED", "PROVIDER_NOT_AVAILABLE",
                  "PHONE_INVALID")
ZERO = Decimal("0")
CENT = Decimal("0.01")

DEFAULT_COLLECTOR = "TESORO"
DEFAULT_SETTINGS: Dict[str, Any] = {
    "collector_entity_code": DEFAULT_COLLECTOR,
    "installment_grace_days": 15,
    "reminder_days_before": 3,
}

# frequency → (months, days) per period
FREQUENCIES: Dict[str, Tuple[int, int]] = {
    "weekly": (0, 7),
    "biweekly": (0, 14),
    "monthly": (1, 0),
    "quarterly": (3, 0),
}
MIN_INSTALLMENTS = 2
MAX_INSTALLMENTS = 12

PAYABLE_STATUSES = ("pending", "overdue")


# ======================================================================
# Pure helpers (unit-tested)
# ======================================================================

def _dec(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value or 0))


def add_months(d: date, months: int) -> date:
    """Calendar month shift, day clamped to the month length (31 Jan + 1 = 28/29 Feb)."""
    y, m = divmod(d.month - 1 + months, 12)
    year, month = d.year + y, m + 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def due_date_at(start: date, frequency: str, index: int) -> date:
    """Due date of tranche `index` (0-based); tranche 0 is due on `start`."""
    if frequency not in FREQUENCIES:
        raise ValueError(f"INSTALLMENT_FREQUENCY_UNSUPPORTED:{frequency}")
    months, days = FREQUENCIES[frequency]
    if months:
        return add_months(start, months * index)
    return start + timedelta(days=days * index)


def installment_schedule(start: date, frequency: str, count: int) -> List[date]:
    return [due_date_at(start, frequency, i) for i in range(count)]


def max_installments_fitting(
    start: date, frequency: str, deadline: Optional[date], cap: int,
) -> int:
    """Largest count ≤ cap whose LAST due date is ≤ deadline (0 if none fits)."""
    cap = min(int(cap or 0), MAX_INSTALLMENTS)
    if deadline is None:
        return cap
    best = 0
    for n in range(1, cap + 1):
        if due_date_at(start, frequency, n - 1) <= deadline:
            best = n
        else:
            break
    return best


def split_equal(total: Decimal, count: int) -> List[Decimal]:
    """Equal XAF-integer tranches; the last tranche takes the remainder.

    5 000 001 / 4 → [1 250 000, 1 250 000, 1 250 000, 1 250 001].
    Cents (if any) also go to the last tranche, so the sum is exact.
    """
    total = _dec(total)
    if count < 1:
        raise ValueError("count must be >= 1")
    base = (total / count).to_integral_value(rounding=ROUND_FLOOR)
    parts = [base] * (count - 1)
    parts.append(total - base * (count - 1))
    return parts


def prorata(amount: Decimal, remaining: Dict[Any, Decimal]) -> Dict[Any, Decimal]:
    """Split `amount` over obligations pro rata of what each still owes.

    XAF integers; the rounding remainder goes to the obligation that owes the
    most, and no obligation ever receives more than it still owes. Raises
    ValueError if `amount` exceeds the total still owed.
    """
    amount = _dec(amount)
    owed = {k: _dec(v) for k, v in remaining.items() if _dec(v) > ZERO}
    total = sum(owed.values(), ZERO)
    if amount <= ZERO:
        return {}
    if amount > total:
        raise ValueError("INSTALLMENT_EXCEEDS_REMAINING")
    if amount == total:
        return dict(owed)
    shares = {
        k: min(v, (amount * v / total).to_integral_value(rounding=ROUND_FLOOR))
        for k, v in owed.items()
    }
    left = amount - sum(shares.values(), ZERO)
    # Distribute the remainder, largest debtor first, capped by what is owed.
    for k in sorted(owed, key=lambda key: (owed[key], str(key)), reverse=True):
        if left <= ZERO:
            break
        room = owed[k] - shares[k]
        take = min(room, left)
        shares[k] += take
        left -= take
    return {k: v for k, v in shares.items() if v > ZERO}


def remaining_due(obligation: Dict[str, Any]) -> Decimal:
    due = _dec(obligation["amount"]) + _dec(obligation.get("penalty_amount"))
    return max(due - _dec(obligation.get("amount_paid")), ZERO)


def split_principal_penalty(
    obligation: Dict[str, Any], portion: Decimal,
) -> Tuple[Decimal, Decimal]:
    """(principal, penalty) parts of `portion`; principal is covered first."""
    portion = _dec(portion)
    paid = _dec(obligation.get("amount_paid"))
    principal_left = max(_dec(obligation["amount"]) - paid, ZERO)
    principal = min(portion, principal_left)
    return principal, portion - principal


# ======================================================================
# Service
# ======================================================================

class LicencePaymentService:
    """Single collector payment + allocations, instalment plans."""

    # ------------------------------------------------------------ config
    @staticmethod
    async def settings(conn, bundle_id: Optional[UUID] = None) -> Dict[str, Any]:
        """Effective payment_collection rule (most specific, enabled, in force)."""
        row = await conn.fetchrow("""
            SELECT config FROM fiscal_config_rules
            WHERE config_type = 'payment_collection'
              AND is_enabled = true
              AND effective_from <= CURRENT_DATE
              AND (effective_to IS NULL OR effective_to >= CURRENT_DATE)
              AND (bundle_id IS NULL OR bundle_id = $1)
              AND fee_type IS NULL AND ministry_id IS NULL AND item_id IS NULL
            ORDER BY specificity DESC, created_at DESC
            LIMIT 1
        """, bundle_id)
        cfg = dict(DEFAULT_SETTINGS)
        if row and row["config"]:
            raw = row["config"]
            if isinstance(raw, str):
                raw = json.loads(raw)
            cfg.update({k: v for k, v in raw.items() if v is not None})
        return cfg

    @staticmethod
    async def fee_entity_map(conn) -> Dict[str, str]:
        rows = await conn.fetch("""
            SELECT DISTINCT validates_fee_type, entity_code
            FROM v_obligation_routing
            WHERE routing_role = 'payment_validator'
        """)
        return {r["validates_fee_type"]: r["entity_code"] for r in rows}

    @staticmethod
    async def collector(conn, bundle_id: Optional[UUID] = None) -> Tuple[str, str]:
        """(collector entity code, its fee_type for service_payments.fee_type).

        The configured collector must be a payment validator; anything else
        falls back to TESORO (fail safe: money must reach a real cash desk).
        """
        cfg = await LicencePaymentService.settings(conn, bundle_id)
        fee_map = await LicencePaymentService.fee_entity_map(conn)
        entity_to_fee = {e: f for f, e in fee_map.items()}
        code = str(cfg.get("collector_entity_code") or DEFAULT_COLLECTOR).upper()
        if code not in entity_to_fee:
            logger.warning(
                "payment_collection collector %s is not a payment validator — "
                "falling back to %s", code, DEFAULT_COLLECTOR,
            )
            code = DEFAULT_COLLECTOR
        return code, entity_to_fee.get(code, "tesoro")

    # ------------------------------------------------------------ L2 core
    @staticmethod
    async def create_bundle_request(
        conn, *, license_row: Dict, user_id: UUID, collector: str,
        form_data: Dict[str, Any], total_amount: Decimal,
        source: str = "citizen_wizard",
    ) -> UUID:
        """BUNDLE_PAYMENT service_request owned by the collector entity.

        One in-flight request per licence (idx_sr_commercial_license_unique):
        a concurrent request surfaces as PAYMENT_ALREADY_IN_PROGRESS.
        """
        from app.modules.service_requests.repositories.service_request_repository import (
            ServiceRequestRepository,
        )
        try:
            sr = await ServiceRequestRepository().create(
                db=conn,
                user_id=user_id,
                workflow_code="BUNDLE_PAYMENT",
                solicitud_type="expedicion",
                form_data=form_data,
                company_id=license_row["company_id"],
                entity_code=collector,
                commercial_license_id=license_row["id"],
                fiscal_year=license_row["fiscal_year"],
                bundle_id=license_row["bundle_id"],
                zone_id=license_row["zone_id"],
                source=source,
            )
        except asyncpg.UniqueViolationError:
            raise ValueError("PAYMENT_ALREADY_IN_PROGRESS")
        except asyncpg.CheckViolationError as ex:
            logger.error(
                "Bundle SR integrity trigger fired unexpectedly: %s (license=%s)",
                ex, license_row["id"],
            )
            raise ValueError("BUNDLE_INTEGRITY_ERROR")
        await conn.execute("""
            UPDATE service_requests
            SET total_amount = $1, base_amount = $1,
                currency = 'XAF', status = 'SUBMITTED',
                submitted_at = NOW()
            WHERE id = $2
        """, total_amount, sr["id"])
        return sr["id"]

    @staticmethod
    def _beneficiary_groups(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        groups: Dict[str, Dict[str, Any]] = {}
        for ln in lines:
            g = groups.setdefault(ln["beneficiary_entity_code"], {
                "entity_code": ln["beneficiary_entity_code"],
                "subtotal": 0.0, "count": 0,
            })
            g["subtotal"] += float(ln["alloc_amount"] + ln["alloc_penalty"])
            g["count"] += 1
        return sorted(groups.values(), key=lambda g: g["entity_code"])

    @staticmethod
    async def create_collector_payment(
        conn, *, license_row: Dict, service_request_id: UUID,
        lines: List[Dict[str, Any]], payment_method: str, user_id: UUID,
        processing_mode: str, collector: str, collector_fee_type: str,
        phone_number: Optional[str] = None, installment: Optional[Dict] = None,
        provider_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """ONE service_payment at the collector + one allocation per line.

        `lines` items: obligation columns (id, fee_type, ministry_id,
        fiscal_service_id, fiscal_service_name/code) + beneficiary_entity_code,
        alloc_amount, alloc_penalty (Decimal).
        """
        from app.modules.payments.models.payment import PaymentMethod
        from app.modules.payments.services.processors.base import PaymentContext
        from app.modules.payments.models.routing import instructions_from
        from app.modules.payments.services.processors.registry import (
            payment_processor_registry,
        )

        try:
            pm_enum = PaymentMethod(payment_method)
        except ValueError:
            raise ValueError(f"INVALID_PAYMENT_METHOD:{payment_method}")

        total = sum((ln["alloc_amount"] + ln["alloc_penalty"] for ln in lines), ZERO)
        if total <= ZERO:
            raise ValueError("NOTHING_TO_PAY")

        calculation_details = {
            "obligations": [
                {
                    "id": str(ln["id"]),
                    "fee_type": ln["fee_type"],
                    "amount": float(ln["alloc_amount"]),
                    "penalty": float(ln["alloc_penalty"]),
                    "name": ln.get("fiscal_service_name") or None,
                    "code": ln.get("fiscal_service_code") or None,
                    "beneficiary": ln["beneficiary_entity_code"],
                }
                for ln in lines
            ],
            "beneficiaries": LicencePaymentService._beneficiary_groups(lines),
            "processing_mode": processing_mode,
            "license_id": str(license_row["id"]),
            # Kept for the receipt bundle detection (receipt_service).
            "target_entity": collector,
            "collector_entity": collector,
        }
        if installment:
            calculation_details["installment"] = {
                "plan_id": str(installment["plan_id"]),
                "installment_id": str(installment["id"]),
                "seq": installment["seq"],
                "count": installment["count"],
            }

        context = PaymentContext(
            service_request_id=str(service_request_id),
            user_id=str(user_id),
            amount=total,
            currency="XAF",
            payment_method=pm_enum,
            tariff_breakdown=calculation_details,
            workflow_code="BUNDLE_PAYMENT",
            service_name=(
                f"Licencia comercial {license_row['fiscal_year']}"
                + (f" - cuota {installment['seq']}/{installment['count']}" if installment else "")
            ),
            user_phone=phone_number,
            metadata={"target_entity_code": collector},
            provider_code=provider_code,
        )
        result = await payment_processor_registry.initiate_payment(conn, context)
        if not result.success:
            if result.error in ROUTING_ERRORS:
                raise ValueError(result.error)  # the payer can act on it
            raise ValueError(f"PAYMENT_INITIATION_FAILED:{collector}:{result.error}")
        payment_id = UUID(str(result.payment_id))

        await conn.execute("""
            UPDATE service_payments
            SET fee_type = $2,
                entity_code = $3::text,
                company_id = $4,
                payment_type = $5,
                treasury_location_id = COALESCE((
                    SELECT el.id
                    FROM entity_locations el
                    JOIN entities e ON e.id = el.entity_id
                    WHERE e.code = $3::text
                      AND el.city_id = $6
                      AND el.is_active = true
                    ORDER BY el.is_main_office DESC NULLS LAST, el.id
                    LIMIT 1
                ), treasury_location_id),
                updated_at = NOW()
            WHERE id = $1
        """, payment_id, collector_fee_type, collector, license_row["company_id"],
            "installment" if installment else "full", license_row.get("city_id"))

        await LicencePaymentService.insert_allocations(
            conn, payment_id, lines, installment["id"] if installment else None,
        )

        reference = result.external_reference or str(payment_id)
        return {
            "payment_id": str(payment_id),
            "payment_reference": reference,
            "redirect_url": result.redirect_url,
            "requires_action": bool(result.requires_action),
            "action_type": result.action_type,
            "expires_at": result.expires_at.isoformat() if result.expires_at else None,
            "instructions": (lambda i: i.model_dump() if i else None)(instructions_from(result)),
            "total_amount": total,
            "beneficiaries": calculation_details["beneficiaries"],
            "collector_entity_code": collector,
        }

    @staticmethod
    async def insert_allocations(
        conn, payment_id, lines: List[Dict[str, Any]],
        installment_id: Optional[UUID] = None,
    ) -> None:
        """One payment_allocations row per line (single INSERT)."""
        await conn.execute("""
            INSERT INTO payment_allocations (
                payment_id, obligation_id, beneficiary_entity_code, ministry_id,
                fiscal_service_id, amount, penalty_amount, installment_id
            )
            SELECT $1, x.obligation_id, x.beneficiary, x.ministry_id,
                   x.fiscal_service_id, x.amount, x.penalty, $8
            FROM unnest($2::uuid[], $3::text[], $4::int[], $5::int[],
                        $6::numeric[], $7::numeric[])
                 AS x(obligation_id, beneficiary, ministry_id, fiscal_service_id,
                      amount, penalty)
        """,
            UUID(str(payment_id)),
            [ln["id"] for ln in lines],
            [ln["beneficiary_entity_code"] for ln in lines],
            [ln.get("ministry_id") for ln in lines],
            [ln.get("fiscal_service_id") for ln in lines],
            [ln["alloc_amount"] for ln in lines],
            [ln["alloc_penalty"] for ln in lines],
            installment_id,
        )

    @staticmethod
    async def build_lines(
        conn, obligations: Iterable[Dict[str, Any]], portions: Dict[Any, Decimal],
    ) -> List[Dict[str, Any]]:
        """Allocation lines for `portions` {obligation_id: amount to cover}."""
        fee_map = await LicencePaymentService.fee_entity_map(conn)
        lines = []
        for ob in obligations:
            portion = portions.get(ob["id"])
            if not portion or portion <= ZERO:
                continue
            principal, penalty = split_principal_penalty(ob, portion)
            ln = dict(ob)
            ln["beneficiary_entity_code"] = fee_map.get(ob["fee_type"], DEFAULT_COLLECTOR)
            ln["alloc_amount"] = principal
            ln["alloc_penalty"] = penalty
            lines.append(ln)
        return lines

    # ------------------------------------------------------------ completion
    @staticmethod
    async def apply_completed_payment(
        conn, payment_id, paid_at: Optional[datetime] = None,
        user_id: Optional[UUID] = None,
    ) -> Optional[Dict[str, Any]]:
        """Apply the allocations of a completed payment (idempotent).

        Returns None when the payment has no allocation (legacy path), else
        {"paid_obligations": [...rows now fully covered...],
         "license_ids": [...licences touched...]}.
        """
        payment_id = UUID(str(payment_id))
        paid_at = paid_at or datetime.now(timezone.utc)

        has_any = await conn.fetchval(
            "SELECT EXISTS (SELECT 1 FROM payment_allocations WHERE payment_id = $1)",
            payment_id,
        )
        if not has_any:
            return None

        async with conn.transaction():
            license_ids = [r["license_id"] for r in await conn.fetch("""
                SELECT DISTINCT lo.license_id
                FROM payment_allocations pa
                JOIN license_obligations lo ON lo.id = pa.obligation_id
                WHERE pa.payment_id = $1
            """, payment_id)]
            # Root lock first (canonical order), deterministic.
            await conn.fetch("""
                SELECT id FROM commercial_licenses
                WHERE id = ANY($1::uuid[]) ORDER BY id FOR UPDATE
            """, license_ids)

            applied = await conn.fetch("""
                UPDATE payment_allocations
                SET applied_at = $2
                WHERE payment_id = $1 AND applied_at IS NULL
                RETURNING obligation_id, amount, penalty_amount, installment_id
            """, payment_id, paid_at)
            if not applied:
                return {"paid_obligations": [], "license_ids": []}

            await conn.execute("""
                UPDATE license_obligations lo
                SET amount_paid = lo.amount_paid + x.total,
                    updated_at = NOW()
                FROM (
                    SELECT obligation_id, SUM(amount + penalty_amount) AS total
                    FROM unnest($1::uuid[], $2::numeric[], $3::numeric[])
                         AS a(obligation_id, amount, penalty_amount)
                    GROUP BY obligation_id
                ) x
                WHERE lo.id = x.obligation_id
            """,
                [r["obligation_id"] for r in applied],
                [r["amount"] for r in applied],
                [r["penalty_amount"] for r in applied],
            )

            paid_rows = await conn.fetch("""
                UPDATE license_obligations
                SET status = 'paid', paid_at = $2,
                    payment_id = COALESCE(payment_id, $1),
                    updated_at = NOW()
                WHERE id = ANY($3::uuid[])
                  AND status IN ('payment_pending', 'selected', 'pending', 'overdue')
                  AND amount_paid >= amount + penalty_amount
                RETURNING id, license_id, bundle_item_id, fiscal_service_id,
                          ministry_id, fee_type, amount, penalty_amount,
                          due_date, payment_id, amount_paid
            """, payment_id, paid_at, [r["obligation_id"] for r in applied])

            over = await conn.fetch("""
                SELECT id, amount_paid, amount + penalty_amount AS due
                FROM license_obligations
                WHERE id = ANY($1::uuid[]) AND amount_paid > amount + penalty_amount
            """, [r["obligation_id"] for r in applied])
            for o in over:
                logger.error(
                    "Obligation %s over-paid: %s received for %s due (payment %s)",
                    o["id"], o["amount_paid"], o["due"], payment_id,
                )

            installment_ids = list({
                r["installment_id"] for r in applied if r["installment_id"]
            })
            if installment_ids:
                await LicencePaymentService._settle_installments(
                    conn, installment_ids, applied, paid_at, user_id,
                )

        return {
            "paid_obligations": [dict(r) for r in paid_rows],
            "license_ids": license_ids,
        }

    @staticmethod
    async def _settle_installments(
        conn, installment_ids: List[UUID], applied, paid_at, user_id,
    ) -> None:
        by_inst: Dict[UUID, Decimal] = {}
        for r in applied:
            if r["installment_id"]:
                by_inst[r["installment_id"]] = (
                    by_inst.get(r["installment_id"], ZERO)
                    + _dec(r["amount"]) + _dec(r["penalty_amount"])
                )
        rows = await conn.fetch("""
            UPDATE license_payment_installments
            SET status = 'paid', paid_at = $2
            WHERE id = ANY($1::uuid[]) AND status <> 'paid'
            RETURNING id, plan_id, seq
        """, installment_ids, paid_at)
        for r in rows:
            plan = await conn.fetchrow("""
                UPDATE license_payment_plans
                SET amount_paid = amount_paid + $2
                WHERE id = $1
                RETURNING id, license_id, installments_count, status
            """, r["plan_id"], by_inst.get(r["id"], ZERO))
            await LicenseRepository.log_event(
                conn, plan["license_id"], "installment_paid",
                event_data={
                    "plan_id": str(plan["id"]), "seq": r["seq"],
                    "amount": float(by_inst.get(r["id"], ZERO)),
                },
                triggered_by=user_id,
            )
            open_left = await conn.fetchval("""
                SELECT COUNT(*) FROM license_payment_installments
                WHERE plan_id = $1 AND status NOT IN ('paid', 'cancelled')
            """, plan["id"])
            if open_left == 0 and plan["status"] in ("active", "defaulted"):
                await conn.execute("""
                    UPDATE license_payment_plans
                    SET status = 'completed', completed_at = NOW()
                    WHERE id = $1
                """, plan["id"])
                await LicenseRepository.log_event(
                    conn, plan["license_id"], "installment_plan_completed",
                    event_data={"plan_id": str(plan["id"])},
                    triggered_by=user_id,
                )

    @staticmethod
    async def release_installments(conn, payment_ids: List[UUID]) -> List[Dict]:
        """Failed / rejected / expired tranche payment: the tranche is payable again."""
        rows = await conn.fetch("""
            UPDATE license_payment_installments
            SET status = CASE WHEN due_date < CURRENT_DATE THEN 'overdue' ELSE 'pending' END,
                payment_id = NULL
            WHERE payment_id = ANY($1::uuid[])
              AND status = 'payment_pending'
            RETURNING id, plan_id, seq, status
        """, payment_ids)
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ L3 plans
    @staticmethod
    async def _lock_license(conn, license_id: UUID) -> Dict:
        await conn.execute("SET LOCAL lock_timeout = '3s'")
        await conn.execute("SET LOCAL statement_timeout = '10s'")
        try:
            row = await conn.fetchrow(
                "SELECT * FROM commercial_licenses WHERE id = $1 FOR UPDATE NOWAIT",
                license_id,
            )
        except asyncpg.LockNotAvailableError:
            raise ValueError("PAYMENT_ALREADY_IN_PROGRESS")
        if not row:
            raise ValueError("LICENSE_NOT_FOUND")
        return dict(row)

    @staticmethod
    async def _bundle(conn, bundle_id) -> Dict:
        row = await conn.fetchrow("""
            SELECT id, bundle_code, installment_eligible, max_installments,
                   installment_frequency, public_installment_visible,
                   deadline_month, deadline_day
            FROM service_bundles WHERE id = $1
        """, bundle_id)
        return dict(row) if row else {}

    @staticmethod
    def _deadline(license_row: Dict, bundle: Dict) -> Optional[date]:
        if license_row.get("deadline"):
            return license_row["deadline"]
        if bundle.get("deadline_month") and bundle.get("deadline_day"):
            year = license_row["fiscal_year"]
            month = bundle["deadline_month"]
            day = min(bundle["deadline_day"], calendar.monthrange(year, month)[1])
            return date(year, month, day)
        return None

    @staticmethod
    async def _payable_obligations(conn, license_id: UUID, statuses=PAYABLE_STATUSES):
        rows = await conn.fetch("""
            SELECT lo.id, lo.fee_type, lo.amount, lo.penalty_amount, lo.amount_paid,
                   lo.status, lo.due_date, lo.license_id, lo.ministry_id,
                   lo.fiscal_service_id,
                   fs.name_es AS fiscal_service_name,
                   fs.service_code AS fiscal_service_code
            FROM license_obligations lo
            LEFT JOIN fiscal_services fs ON fs.id = lo.fiscal_service_id
            WHERE lo.license_id = $1 AND lo.status = ANY($2::text[])
            ORDER BY lo.fee_type, lo.id
        """, license_id, list(statuses))
        return [dict(r) for r in rows]

    @staticmethod
    def _eligibility(
        license_row: Dict, bundle: Dict, total: Decimal, today: date,
    ) -> Dict[str, Any]:
        frequency = bundle.get("installment_frequency") or "monthly"
        deadline = LicencePaymentService._deadline(license_row, bundle)
        cap = min(int(bundle.get("max_installments") or 1), MAX_INSTALLMENTS)
        out: Dict[str, Any] = {
            "eligible": False, "reason": None, "frequency": frequency,
            "deadline": deadline.isoformat() if deadline else None,
            "bundle_max_installments": cap, "max_installments": 0,
            "allowed_counts": [],
        }
        if not bundle.get("installment_eligible"):
            out["reason"] = "INSTALLMENTS_NOT_ELIGIBLE"
            return out
        if frequency not in FREQUENCIES:
            out["reason"] = "INSTALLMENT_FREQUENCY_UNSUPPORTED"
            return out
        if license_row["status"] in ("suspended", "closed") or (
            license_row["status"] in SETTLED_LICENSE_STATUSES
        ):
            out["reason"] = "LICENSE_NOT_PAYABLE"
            return out
        if total <= ZERO:
            out["reason"] = "NO_PAYABLE_OBLIGATIONS"
            return out
        fit = max_installments_fitting(today, frequency, deadline, cap)
        out["max_installments"] = fit
        if fit < MIN_INSTALLMENTS:
            out["reason"] = "INSTALLMENT_WINDOW_EXCEEDED"
            return out
        if total < MIN_INSTALLMENTS:
            out["reason"] = "AMOUNT_TOO_SMALL"
            return out
        out["eligible"] = True
        out["allowed_counts"] = list(range(MIN_INSTALLMENTS, fit + 1))
        return out

    @staticmethod
    async def payment_options(conn, license_id: UUID) -> Dict[str, Any]:
        """What the citizen can do now: pay all, pick obligations, or a plan."""
        from app.modules.fiscal_services.services.bundle_workflow_service import (
            BundleWorkflowService,
        )
        lic = await conn.fetchrow("SELECT * FROM commercial_licenses WHERE id = $1", license_id)
        if not lic:
            raise ValueError("LICENSE_NOT_FOUND")
        lic = dict(lic)
        bundle = await LicencePaymentService._bundle(conn, lic["bundle_id"])
        obligations = await LicencePaymentService._payable_obligations(conn, license_id)
        total = sum((remaining_due(o) for o in obligations), ZERO)
        today = date.today()
        elig = LicencePaymentService._eligibility(lic, bundle, total, today)
        collector, _ = await LicencePaymentService.collector(conn, lic["bundle_id"])
        fee_map = await LicencePaymentService.fee_entity_map(conn)

        previews = []
        for n in elig["allowed_counts"]:
            dates = installment_schedule(today, elig["frequency"], n)
            amounts = split_equal(total, n)
            previews.append({
                "installments_count": n,
                "installments": [
                    {"seq": i + 1, "due_date": d.isoformat(), "amount": float(a)}
                    for i, (d, a) in enumerate(zip(dates, amounts))
                ],
            })

        active = await LicencePaymentService.get_active_plan(conn, license_id)
        # F6b: same routed method list as every other payment screen, so the
        # payer can pick a wallet (requires_provider_choice) and the UI only
        # asks for a phone when a push_request provider serves the method.
        from app.modules.payments.services.connectors.provider_service import (
            citizen_methods_info,
        )
        from app.modules.payments.services.processors.registry import (
            payment_processor_registry,
        )
        payment_methods = await citizen_methods_info(conn, payment_processor_registry)
        in_flight = await conn.fetchval("""
            SELECT COUNT(*) FROM license_obligations
            WHERE license_id = $1 AND status = 'payment_pending'
        """, license_id)

        return {
            "license_id": str(license_id),
            "fiscal_year": lic["fiscal_year"],
            "license_status": lic["status"],
            "collector_entity_code": collector,
            "processing_mode": lic.get("processing_mode"),
            "processing_mode_locked": await BundleWorkflowService.locked_processing_mode(
                conn, lic,
            ),
            "payable_obligations": [
                {
                    "id": str(o["id"]),
                    "fee_type": o["fee_type"],
                    "beneficiary_entity_code": fee_map.get(o["fee_type"], DEFAULT_COLLECTOR),
                    "service_name": o.get("fiscal_service_name"),
                    "service_code": o.get("fiscal_service_code"),
                    "amount": float(o["amount"]),
                    "penalty_amount": float(o["penalty_amount"]),
                    "amount_paid": float(o["amount_paid"]),
                    "remaining": float(remaining_due(o)),
                    "status": o["status"],
                    "due_date": o["due_date"].isoformat() if o.get("due_date") else None,
                }
                for o in obligations
            ],
            "total_remaining": float(total),
            "obligations_in_payment": in_flight,
            "installments": {**elig, "previews": previews,
                             "public_visible": bool(bundle.get("public_installment_visible"))},
            "active_plan": active,
            "payment_methods": payment_methods,
        }

    @staticmethod
    def _plan_dict(plan: Dict, installments: List[Dict]) -> Dict[str, Any]:
        next_due = next(
            (i for i in installments if i["status"] in ("pending", "overdue")), None,
        )
        return {
            "id": str(plan["id"]),
            "license_id": str(plan["license_id"]),
            "status": plan["status"],
            "installments_count": plan["installments_count"],
            "frequency": plan["frequency"],
            "processing_mode": plan["processing_mode"],
            "total_amount": float(plan["total_amount"]),
            "amount_paid": float(plan["amount_paid"]),
            "remaining": float(_dec(plan["total_amount"]) - _dec(plan["amount_paid"])),
            "obligation_ids": [str(o) for o in plan["obligation_ids"]],
            "first_due_date": plan["first_due_date"].isoformat(),
            "last_due_date": plan["last_due_date"].isoformat(),
            "created_at": plan["created_at"].isoformat() if plan.get("created_at") else None,
            "cancelled_at": plan["cancelled_at"].isoformat() if plan.get("cancelled_at") else None,
            "defaulted_at": plan["defaulted_at"].isoformat() if plan.get("defaulted_at") else None,
            "completed_at": plan["completed_at"].isoformat() if plan.get("completed_at") else None,
            "next_installment_seq": next_due["seq"] if next_due else None,
            "installments": [
                {
                    "seq": i["seq"],
                    "due_date": i["due_date"].isoformat(),
                    "amount": float(i["amount"]),
                    "status": i["status"],
                    "payment_id": str(i["payment_id"]) if i.get("payment_id") else None,
                    "payment_reference": i.get("payment_reference"),
                    "paid_at": i["paid_at"].isoformat() if i.get("paid_at") else None,
                    "payable": bool(next_due and i["seq"] == next_due["seq"]),
                }
                for i in installments
            ],
        }

    @staticmethod
    async def _load_plan(conn, plan_id: UUID) -> Optional[Dict[str, Any]]:
        plan = await conn.fetchrow("SELECT * FROM license_payment_plans WHERE id = $1", plan_id)
        if not plan:
            return None
        inst = await conn.fetch("""
            SELECT i.*, sp.payment_reference
            FROM license_payment_installments i
            LEFT JOIN service_payments sp ON sp.id = i.payment_id
            WHERE i.plan_id = $1 ORDER BY i.seq
        """, plan_id)
        return LicencePaymentService._plan_dict(dict(plan), [dict(r) for r in inst])

    @staticmethod
    async def get_active_plan(conn, license_id: UUID) -> Optional[Dict[str, Any]]:
        plan_id = await conn.fetchval("""
            SELECT id FROM license_payment_plans
            WHERE license_id = $1 AND status = 'active'
        """, license_id)
        return await LicencePaymentService._load_plan(conn, plan_id) if plan_id else None

    @staticmethod
    async def create_plan(
        conn, license_id: UUID, user_id: UUID, installments_count: int,
        processing_mode: str, obligation_ids: Optional[List[UUID]] = None,
    ) -> Dict[str, Any]:
        """Create an instalment plan (caller owns the transaction)."""
        from app.modules.fiscal_services.services.bundle_workflow_service import (
            BundleWorkflowService,
        )
        from app.modules.fiscal_services.services.license_service import LicenseService

        lic = await LicencePaymentService._lock_license(conn, license_id)
        if processing_mode not in ("per_line", "consolidated"):
            raise ValueError("INVALID_PROCESSING_MODE")
        await BundleWorkflowService.assert_processing_mode_allowed(conn, lic, processing_mode)

        if await conn.fetchval("""
            SELECT 1 FROM license_payment_plans
            WHERE license_id = $1 AND status = 'active'
        """, license_id):
            raise ValueError("PLAN_ALREADY_ACTIVE")

        payable = await LicencePaymentService._payable_obligations(conn, license_id)
        payable_ids = {o["id"] for o in payable}
        if obligation_ids:
            wanted = set(obligation_ids)
            if not wanted <= payable_ids:
                raise ValueError("OBLIGATION_NOT_PAYABLE")
        else:
            wanted = payable_ids
        if processing_mode == "consolidated" and wanted != payable_ids:
            raise ValueError("CONSOLIDATED_REQUIRES_ALL")
        chosen = [o for o in payable if o["id"] in wanted]
        if not chosen:
            raise ValueError("NO_PAYABLE_OBLIGATIONS")

        total = sum((remaining_due(o) for o in chosen), ZERO)
        bundle = await LicencePaymentService._bundle(conn, lic["bundle_id"])
        today = date.today()
        elig = LicencePaymentService._eligibility(lic, bundle, total, today)
        if not elig["eligible"]:
            if elig["reason"] == "INSTALLMENT_WINDOW_EXCEEDED":
                raise ValueError(f"INSTALLMENT_WINDOW_EXCEEDED:{elig['max_installments']}")
            raise ValueError(elig["reason"])
        if installments_count not in elig["allowed_counts"]:
            if installments_count > elig["max_installments"]:
                raise ValueError(f"INSTALLMENT_WINDOW_EXCEEDED:{elig['max_installments']}")
            raise ValueError(f"INVALID_INSTALLMENTS_COUNT:{elig['max_installments']}")

        frequency = elig["frequency"]
        dates = installment_schedule(today, frequency, installments_count)
        amounts = split_equal(total, installments_count)

        plan_id = await conn.fetchval("""
            INSERT INTO license_payment_plans (
                license_id, installments_count, frequency, processing_mode,
                total_amount, obligation_ids, first_due_date, last_due_date, created_by
            ) VALUES ($1, $2, $3, $4, $5, $6::uuid[], $7, $8, $9)
            RETURNING id
        """, license_id, installments_count, frequency, processing_mode, total,
            [o["id"] for o in chosen], dates[0], dates[-1], user_id)
        await conn.execute("""
            INSERT INTO license_payment_installments (plan_id, seq, due_date, amount)
            SELECT $1, s, d, a
            FROM unnest($2::int[], $3::date[], $4::numeric[]) AS x(s, d, a)
        """, plan_id, list(range(1, installments_count + 1)), dates, amounts)

        moved = await conn.fetch("""
            UPDATE license_obligations
            SET status = 'selected', payment_id = NULL, updated_at = NOW()
            WHERE id = ANY($1::uuid[]) AND status IN ('pending', 'overdue')
            RETURNING id
        """, [o["id"] for o in chosen])
        if len(moved) != len(chosen):
            raise ValueError("OBLIGATION_RACE_CONDITION")

        if lic.get("processing_mode") != processing_mode:
            await conn.execute("""
                UPDATE commercial_licenses
                SET processing_mode = $1, updated_at = NOW() WHERE id = $2
            """, processing_mode, license_id)

        await LicenseRepository.log_event(
            conn, license_id, "installment_plan_created",
            event_data={
                "plan_id": str(plan_id), "installments_count": installments_count,
                "frequency": frequency, "total_amount": float(total),
                "obligations": len(chosen), "processing_mode": processing_mode,
            },
            triggered_by=user_id,
        )
        await LicenseService.update_license_counters(conn, license_id, user_id)
        return await LicencePaymentService._load_plan(conn, plan_id)

    @staticmethod
    async def pay_installment(
        conn, license_id: UUID, plan_id: UUID, seq: int, user_id: UUID,
        payment_method: str, phone_number: Optional[str] = None,
        provider_code: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Pay tranche `seq` — same response shape as bundle initiate_payment."""
        lic = await LicencePaymentService._lock_license(conn, license_id)
        plan = await conn.fetchrow("""
            SELECT * FROM license_payment_plans
            WHERE id = $1 AND license_id = $2 FOR UPDATE
        """, plan_id, license_id)
        if not plan:
            raise ValueError("PLAN_NOT_FOUND")
        if plan["status"] != "active":
            raise ValueError("PLAN_NOT_ACTIVE")
        installments = [dict(r) for r in await conn.fetch("""
            SELECT * FROM license_payment_installments
            WHERE plan_id = $1 ORDER BY seq FOR UPDATE
        """, plan_id)]
        inst = next((i for i in installments if i["seq"] == seq), None)
        if not inst:
            raise ValueError("INSTALLMENT_NOT_FOUND")
        if inst["status"] == "payment_pending":
            raise ValueError("PAYMENT_ALREADY_IN_PROGRESS")
        if inst["status"] not in ("pending", "overdue"):
            raise ValueError("INSTALLMENT_NOT_PAYABLE")
        if any(i["seq"] < seq and i["status"] != "paid" for i in installments):
            raise ValueError("INSTALLMENT_OUT_OF_ORDER")

        obligations = await LicencePaymentService._payable_obligations(
            conn, license_id, statuses=("selected",),
        )
        plan_ids = set(plan["obligation_ids"])
        obligations = [o for o in obligations if o["id"] in plan_ids]
        owed = {o["id"]: remaining_due(o) for o in obligations}
        total_owed = sum(owed.values(), ZERO)
        is_last = not any(
            i["seq"] > seq and i["status"] not in ("paid", "cancelled")
            for i in installments
        )
        amount = total_owed if is_last else min(_dec(inst["amount"]), total_owed)
        if amount <= ZERO:
            raise ValueError("NOTHING_TO_PAY")
        portions = prorata(amount, owed)
        lines = await LicencePaymentService.build_lines(conn, obligations, portions)

        collector, collector_fee = await LicencePaymentService.collector(conn, lic["bundle_id"])
        sr_id = await LicencePaymentService.create_bundle_request(
            conn, license_row=lic, user_id=user_id, collector=collector,
            total_amount=amount,
            form_data={
                "license_id": str(license_id),
                "processing_mode": plan["processing_mode"],
                "obligation_ids": [str(ln["id"]) for ln in lines],
                "company_id": str(lic["company_id"]),
                "installment_plan_id": str(plan_id),
                "installment_seq": seq,
                "collector_entity": collector,
            },
        )
        pay = await LicencePaymentService.create_collector_payment(
            conn, license_row=lic, service_request_id=sr_id, lines=lines,
            payment_method=payment_method, user_id=user_id,
            processing_mode=plan["processing_mode"], collector=collector,
            collector_fee_type=collector_fee, phone_number=phone_number,
            provider_code=provider_code,
            installment={"id": inst["id"], "plan_id": plan_id, "seq": seq,
                         "count": plan["installments_count"]},
        )
        await conn.execute("""
            UPDATE license_payment_installments
            SET status = 'payment_pending', payment_id = $2
            WHERE id = $1
        """, inst["id"], UUID(pay["payment_id"]))
        await conn.execute("""
            UPDATE service_requests
            SET payment_id = $1::uuid, payment_status = 'processing',
                status = 'PAYMENT_PROCESSING'
            WHERE id = $2
        """, pay["payment_id"], sr_id)
        await LicenseRepository.log_event(
            conn, license_id, "payment_initiated",
            event_data={
                "payment_id": pay["payment_id"], "plan_id": str(plan_id),
                "installment_seq": seq, "amount": float(amount),
                "payment_method": payment_method, "collector": collector,
            },
            triggered_by=user_id,
        )
        return LicencePaymentService.payment_response(
            pay, service_request_id=sr_id, payment_method=payment_method,
            processing_mode=plan["processing_mode"], obligations_count=len(lines),
            extra={"installment_plan_id": str(plan_id), "installment_seq": seq},
        )

    @staticmethod
    def payment_response(
        pay: Dict[str, Any], *, service_request_id, payment_method: str,
        processing_mode: str, obligations_count: int,
        extra: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Response of a licence payment initiation (bundle + tranche)."""
        manual = payment_method in ("cash", "check")
        if manual:
            msg = (
                "Su solicitud de pago ha sido registrada. Pague el importe total en la ventanilla.",
                "Votre demande de paiement est enregistrée. Payez le montant total au guichet.",
                "Your payment request has been registered. Pay the full amount at the counter.",
            )
        else:
            msg = (
                "Pago iniciado correctamente.",
                "Paiement initié avec succès.",
                "Payment initiated successfully.",
            )
        out = {
            "success": True,
            "service_request_id": str(service_request_id),
            "payment_id": pay["payment_id"],
            "payment_ids": [pay["payment_id"]],
            "payment_reference": pay["payment_reference"],
            "redirect_url": pay.get("redirect_url"),
            "requires_action": manual or bool(pay.get("requires_action")),
            "action_type": "agent_validation" if manual else pay.get("action_type"),
            "expires_at": pay.get("expires_at"),
            "instructions": pay.get("instructions"),
            "total_amount": float(pay["total_amount"]),
            "obligations_count": obligations_count,
            "processing_mode": processing_mode,
            "collector_entity_code": pay["collector_entity_code"],
            "entity_payments": {
                b["entity_code"]: {"count": b["count"], "amount": b["subtotal"]}
                for b in pay["beneficiaries"]
            },
            "beneficiaries": pay["beneficiaries"],
            "slip_url": (
                f"/api/v1/payments/{pay['payment_id']}/slip" if manual else None
            ),
            "message_es": msg[0],
            "message_fr": msg[1],
            "message_en": msg[2],
        }
        if extra:
            out.update(extra)
        return out

    @staticmethod
    async def cancel_plan(
        conn, license_id: UUID, plan_id: UUID, user_id: UUID,
        privileged: bool, reason: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Citizen: before any payment. Supervisor/admin: any time (no tranche in flight)."""
        from app.modules.fiscal_services.services.license_service import LicenseService

        await LicencePaymentService._lock_license(conn, license_id)
        plan = await conn.fetchrow("""
            SELECT * FROM license_payment_plans
            WHERE id = $1 AND license_id = $2 FOR UPDATE
        """, plan_id, license_id)
        if not plan:
            raise ValueError("PLAN_NOT_FOUND")
        if plan["status"] != "active":
            raise ValueError("PLAN_NOT_ACTIVE")
        stats = await conn.fetchrow("""
            SELECT COUNT(*) FILTER (WHERE status = 'paid') AS paid,
                   COUNT(*) FILTER (WHERE status = 'payment_pending') AS in_flight
            FROM license_payment_installments WHERE plan_id = $1
        """, plan_id)
        if stats["in_flight"]:
            raise ValueError("PLAN_PAYMENT_IN_PROGRESS")
        if stats["paid"] and not privileged:
            raise ValueError("PLAN_ALREADY_STARTED")

        await conn.execute("""
            UPDATE license_payment_installments
            SET status = 'cancelled'
            WHERE plan_id = $1 AND status IN ('pending', 'overdue')
        """, plan_id)
        await conn.execute("""
            UPDATE license_payment_plans
            SET status = 'cancelled', cancelled_by = $2, cancelled_at = NOW(),
                cancel_reason = $3
            WHERE id = $1
        """, plan_id, user_id, (reason or "")[:500] or None)
        released = await conn.fetch("""
            UPDATE license_obligations
            SET status = CASE WHEN due_date IS NOT NULL AND due_date < CURRENT_DATE
                              THEN 'overdue' ELSE 'pending' END,
                updated_at = NOW()
            WHERE id = ANY($1::uuid[]) AND status = 'selected'
            RETURNING id
        """, list(plan["obligation_ids"]))
        await LicenseRepository.log_event(
            conn, license_id, "installment_plan_cancelled",
            event_data={
                "plan_id": str(plan_id), "by_privileged": privileged,
                "reason": reason, "obligations_released": len(released),
                "amount_paid": float(plan["amount_paid"]),
            },
            triggered_by=user_id,
        )
        await LicenseService.update_license_counters(conn, license_id, user_id)
        return await LicencePaymentService._load_plan(conn, plan_id)

    # ------------------------------------------------------------ daily job
    @staticmethod
    async def run_installment_job(conn) -> Dict[str, int]:
        """Overdue marking, default after grace, reminders. One instance (lock by caller)."""
        from app.modules.fiscal_services.services.license_service import LicenseService

        cfg = await LicencePaymentService.settings(conn)
        grace = int(cfg.get("installment_grace_days") or 0)
        remind = int(cfg.get("reminder_days_before") or 0)
        stats = {"overdue": 0, "defaulted": 0, "reminders": 0, "overdue_notices": 0,
                 "default_notices": 0}

        async with conn.transaction():
            overdue = await conn.fetch("""
                UPDATE license_payment_installments i
                SET status = 'overdue'
                FROM license_payment_plans p
                WHERE p.id = i.plan_id AND p.status = 'active'
                  AND i.status = 'pending' AND i.due_date < CURRENT_DATE
                RETURNING i.id, i.seq, i.amount, i.due_date, p.id AS plan_id, p.license_id
            """)
            stats["overdue"] = len(overdue)
            for r in overdue:
                await LicenseRepository.log_event(
                    conn, r["license_id"], "installment_overdue",
                    event_data={"plan_id": str(r["plan_id"]), "seq": r["seq"],
                                "amount": float(r["amount"]),
                                "due_date": r["due_date"].isoformat()},
                )

            defaulted = await conn.fetch("""
                UPDATE license_payment_plans p
                SET status = 'defaulted', defaulted_at = NOW()
                WHERE p.status = 'active'
                  AND EXISTS (
                      SELECT 1 FROM license_payment_installments i
                      WHERE i.plan_id = p.id AND i.status = 'overdue'
                        AND i.due_date + $1::int < CURRENT_DATE
                  )
                  -- Never default while a tranche is being paid: its
                  -- obligations would become payable again while that
                  -- payment can still complete (double charge). The next
                  -- run defaults the plan once the tranche settles or fails.
                  AND NOT EXISTS (
                      SELECT 1 FROM license_payment_installments f
                      WHERE f.plan_id = p.id AND f.status = 'payment_pending'
                  )
                RETURNING p.id, p.license_id, p.obligation_ids, p.amount_paid
            """, grace)
            stats["defaulted"] = len(defaulted)
            for p in defaulted:
                await conn.execute("""
                    UPDATE license_payment_installments
                    SET status = 'cancelled'
                    WHERE plan_id = $1 AND status = 'pending'
                """, p["id"])
                # The remaining debt is due at once: obligations leave the
                # plan as overdue (penalties and reminders apply again).
                await conn.execute("""
                    UPDATE license_obligations
                    SET status = 'overdue', updated_at = NOW()
                    WHERE id = ANY($1::uuid[]) AND status = 'selected'
                """, list(p["obligation_ids"]))
                await LicenseRepository.log_event(
                    conn, p["license_id"], "installment_plan_defaulted",
                    event_data={"plan_id": str(p["id"]), "grace_days": grace,
                                "amount_paid": float(p["amount_paid"])},
                )

            for lic_id in {r["license_id"] for r in overdue} | {p["license_id"] for p in defaulted}:
                await LicenseService.update_license_counters(conn, lic_id)

        # Notifications (best effort, after the state change is committed).
        stats["default_notices"] = await LicencePaymentService._notify_defaulted(
            conn, [p["id"] for p in defaulted],
        )
        stats["overdue_notices"] = await LicencePaymentService._notify(
            conn, "overdue", remind,
        )
        stats["reminders"] = await LicencePaymentService._notify(conn, "reminder", remind)
        return stats

    @staticmethod
    def _owner_lateral() -> str:
        """Licence company owner (one row) — shared by the notification queries."""
        return """
            LEFT JOIN LATERAL (
                SELECT u.id AS user_id, u.email, u.phone_number, u.first_name,
                       u.last_name, u.preferred_language
                FROM user_company_roles ucr JOIN users u ON u.id = ucr.user_id
                WHERE ucr.company_id = cl.company_id AND ucr.role = 'company_owner'
                  AND ucr.is_active = true
                LIMIT 1
            ) u ON true
        """

    @staticmethod
    def _notification_payload(r: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
        """Event payload: recipient + variables of the installment_* templates (migration 348)."""
        site = getattr(app_settings, "FRONTEND_URL", "") or ""
        lang = r.get("preferred_language") or "es"
        lang = lang if lang in ("es", "fr", "en") else "es"
        return {
            "license_id": str(r["license_id"]),
            "user_id": str(r["user_id"]) if r.get("user_id") else None,
            "user_email": r.get("email"),
            "user_phone": r.get("phone_number"),
            "preferred_language": lang,
            "user_name": f"{r.get('first_name') or ''} {r.get('last_name') or ''}".strip(),
            "company_name": r["legal_name"],
            "fiscal_year": r["fiscal_year"],
            "company_url": f"{site.rstrip('/')}/{lang}/dashboard/empresas/{r['company_id']}",
            # Mobile push: open the company screen (allow-listed deep link).
            "metadata": {"deep_link": f"facil://companies/{r['company_id']}"},
            **extra,
        }

    @staticmethod
    async def _notify(conn, kind: str, remind_days: int) -> int:
        """Tranche reminder / overdue notice (installment_* templates, migration 348)."""
        from app.core.events import EventBus, EventType

        if kind == "reminder":
            where = ("i.status = 'pending' AND i.reminder_sent_at IS NULL "
                     "AND i.due_date BETWEEN CURRENT_DATE AND CURRENT_DATE + $1::int")
            column, event = "reminder_sent_at", EventType.INSTALLMENT_REMINDER
        else:
            where = "i.status = 'overdue' AND i.overdue_notice_sent_at IS NULL AND $1::int >= 0"
            column, event = "overdue_notice_sent_at", EventType.INSTALLMENT_OVERDUE
        rows = await conn.fetch(f"""
            SELECT i.id, i.seq, i.amount, i.due_date, p.installments_count,
                   p.amount_paid AS plan_amount_paid,
                   p.total_amount - p.amount_paid AS plan_remaining,
                   p.license_id, cl.fiscal_year, cl.company_id, c.legal_name,
                   u.user_id, u.email, u.phone_number, u.first_name, u.last_name,
                   u.preferred_language
            FROM license_payment_installments i
            JOIN license_payment_plans p ON p.id = i.plan_id AND p.status = 'active'
            JOIN commercial_licenses cl ON cl.id = p.license_id
            JOIN companies c ON c.id = cl.company_id
            {LicencePaymentService._owner_lateral()}
            WHERE {where}
            LIMIT 500
        """, remind_days)
        sent_ids = []
        for r in rows:
            if not r["email"] and not r["phone_number"] and not r["user_id"]:
                sent_ids.append(r["id"])  # nobody to notify: do not retry daily
                continue
            try:
                EventBus.publish_nowait(event, LicencePaymentService._notification_payload(
                    dict(r),
                    obligations_count=1,
                    total_amount=float(r["amount"]),
                    installment_seq=r["seq"],
                    installments_count=r["installments_count"],
                    due_date=r["due_date"].strftime("%d/%m/%Y"),
                    plan_amount_paid=float(r["plan_amount_paid"]),
                    plan_remaining=float(r["plan_remaining"]),
                    message=(
                        f"Cuota {r['seq']}/{r['installments_count']} de su licencia "
                        f"{r['fiscal_year']}: {float(r['amount']):,.0f} XAF, "
                        f"vencimiento {r['due_date'].strftime('%d/%m/%Y')}."
                    ),
                ))
                sent_ids.append(r["id"])
            except Exception as e:  # pragma: no cover - event bus best effort
                logger.warning("Instalment %s notification failed: %s", kind, e)
        if sent_ids:
            await conn.execute(
                f"UPDATE license_payment_installments SET {column} = NOW() "
                f"WHERE id = ANY($1::uuid[])",
                sent_ids,
            )
        return len(sent_ids)

    @staticmethod
    async def _notify_defaulted(conn, plan_ids: List[UUID]) -> int:
        """Plan defaulted: the remaining debt is due at once (best effort)."""
        if not plan_ids:
            return 0
        from app.core.events import EventBus, EventType

        rows = await conn.fetch(f"""
            SELECT p.id, p.license_id, p.installments_count,
                   p.amount_paid AS plan_amount_paid,
                   p.total_amount - p.amount_paid AS plan_remaining,
                   cl.fiscal_year, cl.company_id, c.legal_name,
                   u.user_id, u.email, u.phone_number, u.first_name, u.last_name,
                   u.preferred_language
            FROM license_payment_plans p
            JOIN commercial_licenses cl ON cl.id = p.license_id
            JOIN companies c ON c.id = cl.company_id
            {LicencePaymentService._owner_lateral()}
            WHERE p.id = ANY($1::uuid[])
        """, plan_ids)
        sent = 0
        for r in rows:
            if not r["email"] and not r["phone_number"] and not r["user_id"]:
                continue
            try:
                EventBus.publish_nowait(
                    EventType.INSTALLMENT_PLAN_DEFAULTED,
                    LicencePaymentService._notification_payload(
                        dict(r),
                        total_amount=float(r["plan_remaining"]),
                        installments_count=r["installments_count"],
                        plan_amount_paid=float(r["plan_amount_paid"]),
                        plan_remaining=float(r["plan_remaining"]),
                        message=(
                            f"Plan de pago de su licencia {r['fiscal_year']} incumplido: "
                            f"saldo de {float(r['plan_remaining']):,.0f} XAF exigible."
                        ),
                    ),
                )
                sent += 1
            except Exception as e:  # pragma: no cover - event bus best effort
                logger.warning("Plan default notification failed: %s", e)
        return sent

    # ------------------------------------------------------------ stats
    @staticmethod
    async def plan_stats(conn, fiscal_year: Optional[int] = None) -> Dict[str, Any]:
        row = await conn.fetchrow("""
            SELECT
                COUNT(*) FILTER (WHERE p.status = 'active') AS active,
                COUNT(*) FILTER (WHERE p.status = 'completed') AS completed,
                COUNT(*) FILTER (WHERE p.status = 'defaulted') AS defaulted,
                COUNT(*) FILTER (WHERE p.status = 'cancelled') AS cancelled,
                COALESCE(SUM(p.total_amount - p.amount_paid)
                         FILTER (WHERE p.status = 'active'), 0) AS outstanding,
                COALESCE(SUM(p.total_amount - p.amount_paid)
                         FILTER (WHERE p.status = 'defaulted'), 0) AS defaulted_amount,
                (SELECT COUNT(*) FROM license_payment_installments i
                 JOIN license_payment_plans p2 ON p2.id = i.plan_id
                 JOIN commercial_licenses cl2 ON cl2.id = p2.license_id
                 WHERE p2.status = 'active' AND i.status = 'overdue'
                   AND ($1::int IS NULL OR cl2.fiscal_year = $1)) AS overdue_installments
            FROM license_payment_plans p
            JOIN commercial_licenses cl ON cl.id = p.license_id
            WHERE $1::int IS NULL OR cl.fiscal_year = $1
        """, fiscal_year)
        return {k: (float(v) if isinstance(v, Decimal) else v) for k, v in dict(row).items()}
