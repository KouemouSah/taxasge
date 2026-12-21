"""
Gateway reconciliation — the single path from a bank/gateway event to a
payment state change (phase F1, migration 355).

Every source goes through `process_event`:
  - bank webhooks (`/webhooks/{bank_code}`, `/webhooks/bange`),
  - status polls (processor `check_status`, the 15-minute sweep).

Rules
  1. Normalised status: only `succeeded` can complete a payment;
     `failed` / `cancelled` release the licence obligations and instalment
     tranches in the same transaction; `pending` / `unknown` change nothing.
  2. Integrity: XAF has no minor unit — the gateway amount must be an exact
     integer equal to service_payments.total_amount, in the same currency.
     Anything else is never applied: the event goes to the review queue and
     the treasury supervisors are alerted.
  3. Idempotency: payment_gateway_events UNIQUE (provider, reference, status)
     — a redelivered event is a no-op, a pending→succeeded pair is not lost.
  4. Locks: commercial_licenses (ORDER BY id) → service_payments FOR UPDATE,
     re-read of the status under lock. Side effects (receipt, e-mails,
     appointment confirmation) run after commit.
  5. Money received for a payment that can no longer take it (late payment
     after the abandoned-checkout cancellation, unknown reference) is kept
     in bank_transactions and queued for review — never silently lost,
     never silently applied.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional
from uuid import UUID

from loguru import logger

# --------------------------------------------------------------- constants

NORMALIZED_STATUSES = ("succeeded", "failed", "cancelled", "pending", "unknown")

_STATUS_ALIASES = {
    # success
    "succeeded": "succeeded", "success": "succeeded", "successful": "succeeded",
    "completed": "succeeded", "paid": "succeeded", "captured": "succeeded",
    "approved": "succeeded",
    # failure
    "failed": "failed", "failure": "failed", "error": "failed",
    "declined": "failed", "rejected": "failed", "expired": "failed",
    "timeout": "failed", "timed_out": "failed",
    "authentication_unsuccessful": "failed",
    # cancellation
    "cancelled": "cancelled", "canceled": "cancelled", "voided": "cancelled",
    # still open
    "pending": "pending", "processing": "pending", "initiated": "pending",
    "authorized": "pending", "awaiting_payment": "pending",
    "authentication_initiated": "pending", "authentication_successful": "pending",
}

# Providers whose received money is written to bank_transactions (CHECK
# constraint of the table, migration 362): banks and mobile money operators.
# The simulator never writes to the ledger.
BANK_TRANSACTION_CODES = ("BANGE", "BGFI", "CCEIBANK", "SGBGE", "ECOBANK",
                          "MUNI_DINERO", "GETESA_MONEY", "GIMACPAY")

REVIEW_REASONS = (
    "amount_mismatch", "currency_mismatch", "non_integer_amount",
    "amount_missing", "late_payment", "unmatched", "duplicate_payment",
)
RESOLUTIONS = ("apply", "refund_required", "link")
# E-mail bodies are Spanish (known debt: multilingual communications).
REVIEW_REASON_LABELS_ES = {
    "amount_mismatch": "importe distinto del esperado",
    "currency_mismatch": "moneda distinta",
    "non_integer_amount": "importe con decimales (XAF no tiene decimales)",
    "amount_missing": "importe no comunicado por la pasarela",
    "late_payment": "pago recibido después de la anulación del pago",
    "unmatched": "ninguna referencia de pago coincide",
    "duplicate_payment": "segundo cobro para un lote ya pagado (reembolso a estudiar)",
}

# A gateway event dated further in the future than this is forged or broken.
MAX_FUTURE_SKEW = timedelta(minutes=10)
# Abandoned checkout: re-verified, then cancelled, past this grace period
# (or past the gateway's own expires_at when later).
GATEWAY_ABANDON_HOURS = 48
# Missed-webhook sweep: poll open payments older than this.
SWEEP_MIN_AGE_MINUTES = 15
SWEEP_BATCH = 200

OPEN_STATUSES = ("pending", "processing")
TERMINAL_FAILED = ("failed", "cancelled", "refunded")


def normalize_gateway_status(raw: Any) -> str:
    """Map any bank / gateway status string to the 5 normalised statuses."""
    return _STATUS_ALIASES.get(str(raw or "").strip().lower(), "unknown")


def xaf_units(amount: Any) -> Optional[int]:
    """Exact integer amount, or None (missing, not a number, has decimals)."""
    if amount is None or isinstance(amount, bool):
        return None
    try:
        d = Decimal(str(amount))
    except (InvalidOperation, ValueError):
        return None
    if not d.is_finite() or d != d.to_integral_value():
        return None
    return int(d)


@dataclass
class GatewayEvent:
    provider: str                       # bank code (bank_transactions code)
    provider_reference: str             # bank / gateway transaction id
    status: str                         # normalised status
    source: str                         # 'webhook' | 'poll'
    merchant_reference: Optional[str] = None   # our payment_reference
    payment_id: Optional[UUID] = None   # known payment (poll)
    amount: Optional[Decimal] = None
    currency: Optional[str] = None
    occurred_at: Optional[datetime] = None
    account_number: Optional[str] = None
    account_holder_name: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ReconcileOutcome:
    outcome: str                        # completed/released/linked/batch_completed/review/ignored/duplicate
    event_id: Optional[UUID] = None
    payment_id: Optional[UUID] = None
    bank_transaction_id: Optional[UUID] = None
    review_reason: Optional[str] = None
    detail: Optional[str] = None
    # post-commit work, filled under the transaction
    _completed: Optional[Dict[str, Any]] = None
    _review: Optional[Dict[str, Any]] = None
    _batch_completed: Optional[Dict[str, Any]] = None

    @property
    def duplicate(self) -> bool:
        return self.outcome == "duplicate"


class ReviewError(ValueError):
    """Business refusal of a review resolution (→ HTTP 409/400)."""


class GatewayReconciliationService:
    """Stateless; every method takes the connection."""

    # ============================================================ entry point
    @classmethod
    async def process_event(cls, conn, ev: GatewayEvent) -> ReconcileOutcome:
        ev.status = ev.status if ev.status in NORMALIZED_STATUSES else "unknown"
        ev.currency = (ev.currency or "XAF").upper()[:3]
        if not ev.provider_reference:
            raise ValueError("provider_reference is required")

        # Resolve the payment before any lock (lock order: licences first).
        payment_id = ev.payment_id
        if payment_id is None and ev.merchant_reference:
            payment_id = await conn.fetchval(
                "SELECT id FROM service_payments WHERE payment_reference = $1",
                ev.merchant_reference,
            )

        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '3s'")
            await conn.execute("SET LOCAL statement_timeout = '15s'")
            event_id = await conn.fetchval("""
                INSERT INTO payment_gateway_events (
                    provider, provider_reference, event_status, source,
                    merchant_reference, amount, currency, raw_data
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
                ON CONFLICT (provider, provider_reference, event_status) DO NOTHING
                RETURNING id
            """, ev.provider, ev.provider_reference[:128], ev.status, ev.source,
                (ev.merchant_reference or None), ev.amount, ev.currency,
                json.dumps(ev.raw or {}, default=str))
            if event_id is None:
                existing = await conn.fetchrow("""
                    SELECT id, service_payment_id, bank_transaction_id
                    FROM payment_gateway_events
                    WHERE provider = $1 AND provider_reference = $2 AND event_status = $3
                """, ev.provider, ev.provider_reference[:128], ev.status)
                return ReconcileOutcome(
                    outcome="duplicate",
                    event_id=existing["id"] if existing else None,
                    payment_id=existing["service_payment_id"] if existing else None,
                    bank_transaction_id=existing["bank_transaction_id"] if existing else None,
                )

            if payment_id is None:
                out = await cls._unmatched(conn, ev)
            else:
                await cls._lock_licences(conn, payment_id)
                payment = await conn.fetchrow(
                    "SELECT * FROM service_payments WHERE id = $1 FOR UPDATE",
                    payment_id,
                )
                if payment is None:
                    out = await cls._unmatched(conn, ev)
                elif ev.status == "succeeded":
                    out = await cls._on_success(conn, ev, dict(payment))
                elif ev.status in ("failed", "cancelled"):
                    out = await cls._on_failure(conn, ev, dict(payment))
                else:
                    out = ReconcileOutcome("ignored", payment_id=payment["id"],
                                           detail=f"status_{ev.status}")
                    await cls._touch_checked(conn, payment["id"])

            out.event_id = event_id
            await conn.execute("""
                UPDATE payment_gateway_events
                SET outcome = $2, service_payment_id = $3, bank_transaction_id = $4,
                    review_reason = $5, detail = $6, updated_at = NOW()
                WHERE id = $1
            """, event_id, out.outcome, out.payment_id, out.bank_transaction_id,
                out.review_reason, out.detail)

        await cls._after_commit(conn, out)
        return out

    # ============================================================ success
    @classmethod
    async def _on_success(cls, conn, ev: GatewayEvent, p: Dict[str, Any]) -> ReconcileOutcome:
        pid = p["id"]
        status = str(p["status"])
        reason = cls._integrity_problem(ev, p)

        if status in OPEN_STATUSES:
            if reason:
                return await cls._to_review(conn, ev, p, reason)
            bt_id = await cls._insert_bank_transaction(conn, ev, pid, reconciled=True) \
                if ev.source == "webhook" else None
            done = await cls.complete_payment(conn, p, ev.provider_reference, bt_id)
            return ReconcileOutcome("completed", payment_id=pid, bank_transaction_id=bt_id,
                                    _completed=done)

        if status == "completed":
            # The same payment seen again (poll, then the webhook, or two
            # references of one checkout): link the bank notification once.
            if ev.source == "webhook" and p.get("bank_transaction_id") is None and not reason:
                bt_id = await cls._insert_bank_transaction(conn, ev, pid, reconciled=True)
                await conn.execute(
                    "UPDATE service_payments SET bank_transaction_id = $2, updated_at = NOW() "
                    "WHERE id = $1", pid, bt_id)
                return ReconcileOutcome("linked", payment_id=pid, bank_transaction_id=bt_id)
            if reason:
                return await cls._to_review(conn, ev, p, reason)
            return ReconcileOutcome("ignored", payment_id=pid, detail="already_completed")

        # failed / cancelled / refunded: the payment can no longer take money.
        return await cls._to_review(conn, ev, p, reason or "late_payment")

    @staticmethod
    def _integrity_problem(ev: GatewayEvent, p: Dict[str, Any]) -> Optional[str]:
        if ev.amount is None:
            return "amount_missing"
        units = xaf_units(ev.amount)
        if units is None:
            return "non_integer_amount"
        if ev.currency != str(p.get("currency") or "XAF").upper():
            return "currency_mismatch"
        if units != xaf_units(p.get("total_amount")):
            return "amount_mismatch"
        return None

    # ============================================================ failure
    @classmethod
    async def _on_failure(cls, conn, ev: GatewayEvent, p: Dict[str, Any]) -> ReconcileOutcome:
        if str(p["status"]) not in OPEN_STATUSES:
            return ReconcileOutcome("ignored", payment_id=p["id"],
                                    detail=f"payment_{p['status']}")
        released = await cls._fail_locked(conn, p["id"], ev.status,
                                          reason=f"gateway_{ev.status}")
        return ReconcileOutcome("released", payment_id=p["id"],
                                detail=f"obligations_released={released}")

    @classmethod
    async def fail_payment(cls, conn, payment_id, status: str, reason: str) -> bool:
        """Cancel / fail an open electronic payment (own transaction, lock
        order respected). False when the payment is no longer open."""
        status = "cancelled" if status == "cancelled" else "failed"
        payment_id = UUID(str(payment_id))
        async with conn.transaction():
            await cls._lock_licences(conn, payment_id)
            row = await conn.fetchrow(
                "SELECT id, status FROM service_payments WHERE id = $1 FOR UPDATE",
                payment_id,
            )
            if not row or str(row["status"]) not in OPEN_STATUSES:
                return False
            await cls._fail_locked(conn, payment_id, status, reason=reason)
            return True

    @staticmethod
    async def _fail_locked(conn, payment_id, status: str, reason: str) -> int:
        from app.modules.fiscal_services.services.license_service import LicenseService

        await conn.execute("""
            UPDATE service_payments
            SET status = $2::payment_status_enum, gateway_checked_at = NOW(),
                updated_at = NOW()
            WHERE id = $1 AND status IN ('pending', 'processing')
        """, payment_id, status)
        return await LicenseService.release_payment_obligations(conn, payment_id, reason=reason)

    # ============================================================ completion
    @classmethod
    async def complete_payment(cls, conn, p: Dict[str, Any], provider_reference: Optional[str],
                               bank_transaction_id: Optional[UUID],
                               user_id: Optional[UUID] = None) -> Dict[str, Any]:
        """Complete a locked open payment: payment, request, licence
        obligations, outbox — one transaction (caller's). Returns the data
        the post-commit side effects need."""
        from app.modules.fiscal_services.services.license_service import LicenseService
        from app.modules.payments.services.processors.manual_processor import manual_processor
        from app.modules.service_requests.services.assignment_outbox_service import (
            assignment_outbox_service,
        )

        paid_at = datetime.now(timezone.utc)
        updated = await conn.fetchrow("""
            UPDATE service_payments
            SET status = 'completed', workflow_status = 'completed',
                paid_at = $2,
                gateway_transaction_id = COALESCE(gateway_transaction_id, $3),
                bank_transaction_id = COALESCE($4, bank_transaction_id),
                gateway_checked_at = NOW(),
                updated_at = NOW()
            WHERE id = $1 AND status <> 'completed'
            RETURNING *
        """, p["id"], paid_at, provider_reference, bank_transaction_id)
        if updated is None:
            return {}
        updated = dict(updated)

        if updated.get("service_request_id"):
            # Same request / bundle / batch propagation as a counter validation.
            await manual_processor.sync_request_after_payment(conn, updated, paid_at, None)
            sr = await conn.fetchrow("""
                SELECT status, workflow_code, entity_code, entity_location_id
                FROM service_requests WHERE id = $1
            """, updated["service_request_id"])
            if sr and sr["status"] == "PAID" and sr["entity_code"]:
                await assignment_outbox_service.enqueue(
                    db=conn,
                    service_request_id=updated["service_request_id"],
                    workflow_code=sr["workflow_code"],
                    entity_code=sr["entity_code"],
                    entity_location_id=sr["entity_location_id"],
                    payment_id=str(updated["id"]),
                    payment_method=str(updated["payment_method"]),
                )

        # Licence obligations / allocations / instalments (idempotent).
        await LicenseService.on_payment_completed(conn, updated["id"], user_id=user_id)
        return {"payment": updated, "paid_at": paid_at}

    # ============================================================ review
    @classmethod
    async def _to_review(cls, conn, ev: GatewayEvent, p: Optional[Dict[str, Any]],
                         reason: str) -> ReconcileOutcome:
        bt_id = None
        # Money reported received: keep it in the bank ledger (unreconciled).
        if ev.amount is not None and Decimal(str(ev.amount)) > 0 \
                and ev.provider in BANK_TRANSACTION_CODES:
            bt_id = await cls._insert_bank_transaction(conn, ev, None, reconciled=False)
        if p is not None:
            await cls._touch_checked(conn, p["id"])
        logger.error(
            "Gateway event needs review | provider={} ref={} reason={} payment={}",
            ev.provider, ev.provider_reference, reason, p["id"] if p else None,
        )
        return ReconcileOutcome(
            "review", payment_id=p["id"] if p else None, bank_transaction_id=bt_id,
            review_reason=reason,
            _review={
                "payment_reference": (p or {}).get("payment_reference") or ev.merchant_reference or "-",
                "provider": ev.provider,
                "provider_reference": ev.provider_reference,
                "amount": str(ev.amount) if ev.amount is not None else "-",
                "currency": ev.currency,
                "expected_amount": str(xaf_units((p or {}).get("total_amount")) or "-"),
                "review_reason": reason,
            },
        )

    # ============================================================ unmatched
    @classmethod
    async def _unmatched(cls, conn, ev: GatewayEvent) -> ReconcileOutcome:
        """No single payment matches: a batch reference (ONE provider
        transaction for N payments, stored on batch_requests) or money to
        review. Batch rules mirror the single payment (F3): success completes
        all open payments, failed / cancelled releases them (batch
        PAYMENT_FAILED, the citizen pays again), anything else changes
        nothing. Replays are no-ops (the batch is no longer PAYMENT_PENDING)."""
        refs = [r for r in (ev.provider_reference, ev.merchant_reference) if r]
        batch = await conn.fetchrow("""
            SELECT id, reference, status, total_amount, currency, gateway_transaction_id
            FROM batch_requests
            WHERE gateway_transaction_id = ANY($1::text[])
               OR gateway_reference = ANY($1::text[])
            ORDER BY id LIMIT 1
            FOR UPDATE
        """, refs)

        if ev.status in ("failed", "cancelled"):
            if batch is None:
                return ReconcileOutcome("ignored", detail="no_matching_payment")
            if batch["status"] != "PAYMENT_PENDING":
                return ReconcileOutcome("ignored", detail=f"batch={batch['id']} {batch['status']}")
            if ev.provider_reference != batch["gateway_transaction_id"]:
                # Only the provider transaction the batch is waiting on may
                # release it; a merchant-reference match alone (another
                # attempt, a forged or confused event) never does.
                return ReconcileOutcome("ignored",
                                        detail=f"batch={batch['id']} transaction_mismatch")
            from app.modules.batch_requests.services.batch_persist_service import (
                BatchPersistService,
            )
            released = await BatchPersistService.release_batch_payment(
                conn, batch["id"], ev.status, reason=f"gateway_{ev.status}")
            return ReconcileOutcome("released",
                                    detail=f"batch={batch['id']} payments_released={released}")

        if ev.status != "succeeded":
            if batch is not None:
                await cls._touch_batch_checked(conn, batch["id"])
            return ReconcileOutcome("ignored", detail=f"status_{ev.status}" if batch
                                    else "no_matching_payment")

        if batch is not None and batch["status"] != "PAYMENT_PENDING":
            if batch["status"] == "PAYMENT_FAILED":
                # Money after the batch payment was failed / expired: kept in
                # the bank ledger and reviewed, never applied silently.
                out = await cls._to_review(conn, ev, None, "late_payment")
            elif ev.provider_reference == batch["gateway_transaction_id"]:
                # The transaction that paid the batch, seen again (poll then
                # webhook): record the bank notification once (idempotent
                # upsert on bank_code/bank_reference), nothing else.
                bt_id = await cls._insert_bank_transaction(conn, ev, None, reconciled=True) \
                    if ev.source == "webhook" else None
                out = ReconcileOutcome("linked" if bt_id else "ignored",
                                       bank_transaction_id=bt_id)
            else:
                # A DIFFERENT successful transaction for a batch no longer
                # waiting for money: a double payment. Never dropped: it is
                # in the bank ledger and alerted for a refund decision.
                out = await cls._to_review(conn, ev, None, "duplicate_payment")
            out.detail = f"batch={batch['id']} {batch['status']}"
            return out
        if batch:
            reason = cls._integrity_problem(ev, batch)
            if reason:
                out = await cls._to_review(conn, ev, None, reason)
                out.detail = f"batch={batch['id']}"
                return out
            from app.modules.batch_requests.services.batch_persist_service import (
                BatchPersistService,
            )
            bt_id = await cls._insert_bank_transaction(conn, ev, None, reconciled=True) \
                if ev.source == "webhook" else None
            paid_at = datetime.now(timezone.utc)
            fan = await BatchPersistService.fan_out_batch_completion(
                db=conn, batch_id=batch["id"], paid_at=paid_at,
            ) or {}
            return ReconcileOutcome(
                "batch_completed", bank_transaction_id=bt_id, detail=f"batch={batch['id']}",
                _batch_completed={
                    "batch_id": batch["id"], "batch_reference": batch.get("reference"),
                    "payment_ids": [p["id"] for p in fan.get("payments", [])],
                    "paid_at": paid_at,
                })
        return await cls._to_review(conn, ev, None, "unmatched")

    # ============================================================ helpers
    @staticmethod
    async def _lock_licences(conn, payment_id) -> None:
        """Canonical root lock: every licence the payment touches, by id."""
        ids = [r["license_id"] for r in await conn.fetch("""
            SELECT DISTINCT license_id FROM (
                SELECT license_id FROM license_obligations WHERE payment_id = $1
                UNION ALL
                SELECT lo.license_id FROM payment_allocations pa
                JOIN license_obligations lo ON lo.id = pa.obligation_id
                WHERE pa.payment_id = $1
                UNION ALL
                SELECT p.license_id FROM license_payment_installments i
                JOIN license_payment_plans p ON p.id = i.plan_id
                WHERE i.payment_id = $1
            ) t ORDER BY license_id
        """, payment_id)]
        if ids:
            await conn.fetch("""
                SELECT id FROM commercial_licenses
                WHERE id = ANY($1::uuid[]) ORDER BY id FOR UPDATE
            """, ids)

    @staticmethod
    async def _touch_batch_checked(conn, batch_id) -> None:
        await conn.execute(
            "UPDATE service_payments SET gateway_checked_at = NOW() "
            "WHERE batch_id = $1 AND status IN ('pending', 'processing')", batch_id)

    @staticmethod
    async def _touch_checked(conn, payment_id) -> None:
        await conn.execute(
            "UPDATE service_payments SET gateway_checked_at = NOW() WHERE id = $1",
            payment_id)

    @staticmethod
    async def _insert_bank_transaction(conn, ev: GatewayEvent, payment_id,
                                       reconciled: bool) -> Optional[UUID]:
        if ev.provider not in BANK_TRANSACTION_CODES:
            return None
        return await conn.fetchval("""
            INSERT INTO bank_transactions (
                bank_code, bank_reference, bank_transaction_date, amount, currency,
                account_number, account_holder_name, service_payment_id, status,
                reconciled_at, raw_data, created_at
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9::varchar,
                      CASE WHEN $9::varchar = 'reconciled' THEN NOW() END, $10::jsonb, NOW())
            ON CONFLICT (bank_code, bank_reference) DO UPDATE
                SET bank_code = EXCLUDED.bank_code
            RETURNING id
        """, ev.provider, ev.provider_reference[:128],
            ev.occurred_at or datetime.now(timezone.utc),
            ev.amount, ev.currency, ev.account_number, ev.account_holder_name,
            payment_id, "reconciled" if reconciled else "unreconciled",
            json.dumps(ev.raw or {}, default=str))

    # ============================================================ after commit
    @classmethod
    async def _after_commit(cls, conn, out: ReconcileOutcome) -> None:
        if out._completed and out._completed.get("payment"):
            await cls.completion_side_effects(conn, out._completed["payment"],
                                              out._completed["paid_at"])
        if out._batch_completed:
            await cls.batch_completion_side_effects(conn, out._batch_completed)
        if out._review:
            await cls.alert_review(conn, out._review)

    @classmethod
    async def completion_side_effects(cls, conn, payment: Dict[str, Any],
                                      paid_at: datetime) -> None:
        """Receipt, appointment confirmation, PAYMENT_COMPLETED. Never raises:
        the payment is committed; a missing receipt PDF is regenerated by the
        receipt-pdf-regeneration job."""
        from app.core.events import EventBus, EventType

        payment_id = str(payment["id"])
        user = await cls._payer(conn, payment)
        receipt_number, receipt_url = await cls._issue_receipt(conn, payment, user)

        if payment.get("service_request_id"):
            await cls.confirm_appointment(conn, payment_id)

        try:
            await EventBus.publish(EventType.PAYMENT_COMPLETED, {
                "payment_id": payment_id,
                "user_id": str(payment["user_id"]),
                "service_request_id": str(payment["service_request_id"])
                if payment.get("service_request_id") else None,
                "amount": float(payment["total_amount"]),
                "currency": payment["currency"],
                "payment_method": str(payment["payment_method"]),
                "receipt_number": receipt_number,
                "receipt_url": receipt_url,
                "gateway_transaction_id": payment.get("gateway_transaction_id"),
                "user_email": user["email"] if user else None,
                "user_phone": user["phone"] if user else None,
                "preferred_language": (user["preferred_language"] or "es") if user else "es",
                "date": paid_at.strftime("%d/%m/%Y"),
            })
        except Exception as e:
            logger.error(f"PAYMENT_COMPLETED not published for {payment_id}: {e}")

    @classmethod
    async def batch_completion_side_effects(cls, conn, data: Dict[str, Any]) -> None:
        """After a batch reference was paid (F3): one official receipt PER
        payment (each request is paid on its own, same receipt path as a
        single gateway payment — reversements and the request pages read
        them) and ONE PAYMENT_COMPLETED for the batch (one notification for
        one payer action, like BATCH_SUBMITTED; no service_request_id, the
        requests were queued by the fan-out outbox). Batches hold no
        appointment. Never raises."""
        from app.core.events import EventBus, EventType

        payments = []
        for pid in data.get("payment_ids") or []:
            try:
                row = await conn.fetchrow("SELECT * FROM service_payments WHERE id = $1", pid)
            except Exception as e:
                logger.error(f"Batch payment {pid} not reloaded for its receipt: {e}")
                continue
            if row is not None:
                payments.append(dict(row))
        if not payments:
            return
        user = await cls._payer(conn, payments[0])
        for p in payments:
            await cls._issue_receipt(conn, p, user)
        paid_at = data.get("paid_at") or datetime.now(timezone.utc)
        try:
            await EventBus.publish(EventType.PAYMENT_COMPLETED, {
                "payment_id": str(payments[0]["id"]),
                "user_id": str(payments[0]["user_id"]),
                "service_request_id": None,
                "batch_id": str(data["batch_id"]),
                "batch_reference": data.get("batch_reference"),
                "reference": data.get("batch_reference"),
                "items_count": len(payments),
                "amount": float(sum(Decimal(str(p["total_amount"])) for p in payments)),
                "currency": payments[0]["currency"],
                "payment_method": str(payments[0]["payment_method"]),
                "receipt_number": None,
                "receipt_url": None,
                "user_email": user["email"] if user else None,
                "user_phone": user["phone"] if user else None,
                "preferred_language": (user["preferred_language"] or "es") if user else "es",
                "date": paid_at.strftime("%d/%m/%Y"),
            })
        except Exception as e:
            logger.error(f"PAYMENT_COMPLETED not published for batch {data.get('batch_id')}: {e}")

    @staticmethod
    async def _payer(conn, payment: Dict[str, Any]):
        try:
            return await conn.fetchrow("""
                SELECT id, email, phone_number AS phone, first_name, last_name,
                       document_number, preferred_language
                FROM users WHERE id = $1
            """, payment["user_id"])
        except Exception as e:
            logger.warning(f"Payment {payment['id']}: payer not loaded: {e}")
            return None

    @staticmethod
    async def _issue_receipt(conn, payment: Dict[str, Any], user):
        """(receipt_number, receipt_url) of a completed gateway payment; an
        official number is allocated even when the PDF fails. Never raises."""
        from app.modules.payments.services.receipt_service import receipt_service

        payment_id = str(payment["id"])
        receipt_number = receipt_url = None
        try:
            service = None
            if payment.get("service_request_id"):
                service = await conn.fetchrow("""
                    SELECT id, reference, workflow_code, solicitud_type, entity_code
                    FROM service_requests WHERE id = $1
                """, payment["service_request_id"])
            res = await receipt_service.generate_and_store_receipt(
                db=conn, payment_id=payment_id, user_id=str(payment["user_id"]),
                payment_data=dict(payment), user_data=dict(user) if user else {},
                service_data=dict(service) if service else None,
                language=(user["preferred_language"] if user and user["preferred_language"] else "es"),
            )
            receipt_number, receipt_url = res.get("receipt_number"), res.get("receipt_url")
        except Exception as e:
            logger.error(f"Receipt generation failed for gateway payment {payment_id}: {e}")
            try:
                receipt_number = await receipt_service.generate_receipt_number_from_db(conn)
                await conn.execute(
                    "UPDATE service_payments SET receipt_number = $1 "
                    "WHERE id = $2::uuid AND receipt_number IS NULL",
                    receipt_number, payment_id)
            except Exception as e2:
                logger.error(f"Receipt number fallback failed for {payment_id}: {e2}")
        return receipt_number, receipt_url

    @staticmethod
    async def confirm_appointment(conn, payment_id: str) -> None:
        """Confirm the appointment held for the request of this payment."""
        try:
            from app.modules.service_requests.services.appointment_service import (
                appointment_service,
            )
            sr_id = await conn.fetchval(
                "SELECT id FROM service_requests WHERE payment_id = $1", payment_id)
            if sr_id:
                res = await appointment_service.confirm_hold(conn, sr_id)
                if not res.success:
                    logger.warning(f"Appointment of request {sr_id} not confirmed: {res.error}")
        except Exception as e:
            logger.error(f"Appointment confirmation failed for payment {payment_id}: {e}")

    @staticmethod
    async def alert_review(conn, data: Dict[str, Any]) -> int:
        """One PAYMENT_REVIEW_REQUIRED per treasury supervisor. Never raises."""
        try:
            from app.core.events import EventBus, EventType

            rows = await conn.fetch("""
                SELECT DISTINCT u.id, u.email, u.phone_number, u.full_name,
                       u.preferred_language
                FROM agent_profiles ap
                JOIN users u ON u.id = ap.user_id
                JOIN entities e ON e.id = ap.entity_id
                WHERE e.code = 'TESORO' AND ap.is_active AND ap.is_supervisor
                  AND u.email IS NOT NULL
            """)
            payload = {
                "payment_reference": data["payment_reference"],
                "amount": data["amount"],
                "currency": data["currency"],
                # extra template variables travel in metadata (spread last
                # by the notification handler's context builder)
                "metadata": {
                    "provider": data["provider"],
                    "provider_reference": data["provider_reference"],
                    "expected_amount": data["expected_amount"],
                    "review_reason": REVIEW_REASON_LABELS_ES.get(
                        data["review_reason"], data["review_reason"]),
                },
            }
            for r in rows:
                EventBus.publish_nowait(EventType.PAYMENT_REVIEW_REQUIRED, {
                    **payload,
                    "user_id": str(r["id"]),
                    "user_email": r["email"],
                    "user_phone": r["phone_number"],
                    "user_name": r["full_name"],
                    "preferred_language": r["preferred_language"] or "es",
                })
            return len(rows)
        except Exception as e:
            logger.error(f"Payment review alert not sent: {e}")
            return 0

    # ============================================================ review queue
    @staticmethod
    async def list_reviews(conn, *, open_only: bool = True, limit: int = 50,
                           offset: int = 0) -> Dict[str, Any]:
        where = "e.outcome = 'review'" + (" AND e.resolved_at IS NULL" if open_only else "")
        total = await conn.fetchval(
            f"SELECT COUNT(*) FROM payment_gateway_events e WHERE {where}")
        rows = await conn.fetch(f"""
            SELECT e.id, e.provider, e.provider_reference, e.event_status, e.source,
                   e.merchant_reference, e.amount, e.currency, e.review_reason,
                   e.detail, e.resolution, e.resolution_note, e.resolved_at,
                   e.created_at, e.bank_transaction_id,
                   sp.id AS payment_id, sp.payment_reference,
                   sp.total_amount AS expected_amount, sp.currency AS expected_currency,
                   sp.status::text AS payment_status, sp.fee_type,
                   u.full_name AS payer_name,
                   r.full_name AS resolved_by_name
            FROM payment_gateway_events e
            LEFT JOIN service_payments sp ON sp.id = e.service_payment_id
            LEFT JOIN users u ON u.id = sp.user_id
            LEFT JOIN users r ON r.id = e.resolved_by
            WHERE {where}
            ORDER BY e.created_at
            LIMIT $1 OFFSET $2
        """, limit, offset)
        return {"items": [dict(r) for r in rows], "total": total or 0}

    @classmethod
    async def resolve_review(cls, conn, event_id: UUID, resolution: str, note: str,
                             user_id: UUID, payment_id: Optional[UUID] = None) -> Dict[str, Any]:
        """apply | refund_required | link — justification mandatory."""
        if resolution not in RESOLUTIONS:
            raise ReviewError("INVALID_RESOLUTION")
        note = (note or "").strip()
        if len(note) < 10:
            raise ReviewError("JUSTIFICATION_REQUIRED")

        completed = None
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '3s'")
            pre = await conn.fetchrow(
                "SELECT service_payment_id FROM payment_gateway_events WHERE id = $1", event_id)
            if pre is None:
                raise LookupError("EVENT_NOT_FOUND")
            target = payment_id if resolution == "link" else pre["service_payment_id"]
            if target is not None:
                await cls._lock_licences(conn, target)
            ev = await conn.fetchrow(
                "SELECT * FROM payment_gateway_events WHERE id = $1 FOR UPDATE", event_id)
            if ev["outcome"] != "review" or ev["resolved_at"] is not None:
                raise ReviewError("REVIEW_ALREADY_RESOLVED")
            p = None
            if target is not None:
                p = await conn.fetchrow(
                    "SELECT * FROM service_payments WHERE id = $1 FOR UPDATE", target)
                p = dict(p) if p else None

            if resolution == "apply":
                completed = await cls._resolve_apply(conn, ev, p, user_id)
                final = "applied"
            elif resolution == "refund_required":
                await cls._resolve_refund(conn, ev, p)
                final = "refund_required"
            else:
                await cls._resolve_link(conn, ev, p, user_id)
                final = "linked"

            await conn.execute("""
                UPDATE payment_gateway_events
                SET resolution = $2, resolution_note = $3, resolved_by = $4,
                    resolved_at = NOW(), updated_at = NOW(),
                    service_payment_id = COALESCE($5, service_payment_id)
                WHERE id = $1
            """, event_id, final, note, user_id, (p or {}).get("id"))

        if completed and completed.get("payment"):
            await cls.completion_side_effects(conn, completed["payment"], completed["paid_at"])
        return {"event_id": str(event_id), "resolution": final,
                "payment_id": str(p["id"]) if p else None}

    @classmethod
    async def _resolve_apply(cls, conn, ev, p, user_id) -> Dict[str, Any]:
        """Late payment: the money arrived after the checkout was cancelled.
        Re-attach and complete only if nothing was paid since."""
        if ev["review_reason"] != "late_payment" or p is None:
            raise ReviewError("APPLY_ONLY_FOR_LATE_PAYMENT")
        if str(p["status"]) not in ("failed", "cancelled"):
            raise ReviewError("PAYMENT_NOT_REOPENABLE")
        fake = GatewayEvent(provider=ev["provider"], provider_reference=ev["provider_reference"],
                            status="succeeded", source=ev["source"], amount=ev["amount"],
                            currency=ev["currency"])
        if cls._integrity_problem(fake, p):
            raise ReviewError("AMOUNT_OR_CURRENCY_MISMATCH")

        if p.get("fee_type"):
            allocs = await conn.fetch("""
                SELECT pa.obligation_id, pa.amount, pa.penalty_amount, pa.installment_id,
                       lo.status AS ob_status, lo.payment_id AS ob_payment,
                       lo.amount AS ob_amount, lo.penalty_amount AS ob_penalty,
                       lo.amount_paid
                FROM payment_allocations pa
                JOIN license_obligations lo ON lo.id = pa.obligation_id
                WHERE pa.payment_id = $1 AND pa.applied_at IS NULL
            """, p["id"])
            if not allocs:
                # Legacy licence payment: the released obligations kept no
                # trace of it — cannot be re-attached safely.
                raise ReviewError("LEGACY_PAYMENT_NOT_REAPPLICABLE")
            for a in allocs:
                due = (a["ob_amount"] or 0) + (a["ob_penalty"] or 0)
                if a["ob_status"] not in ("pending", "overdue", "selected") \
                        or a["ob_payment"] is not None \
                        or (a["amount_paid"] or 0) + a["amount"] + a["penalty_amount"] > due:
                    raise ReviewError("OBLIGATIONS_PAID_OR_TAKEN_SINCE")
            inst_ids = [a["installment_id"] for a in allocs if a["installment_id"]]
            if inst_ids:
                busy = await conn.fetchval("""
                    SELECT COUNT(*) FROM license_payment_installments
                    WHERE id = ANY($1::uuid[])
                      AND (status NOT IN ('pending', 'overdue') OR payment_id IS NOT NULL)
                """, inst_ids)
                if busy:
                    raise ReviewError("INSTALMENT_PAID_OR_TAKEN_SINCE")
                await conn.execute("""
                    UPDATE license_payment_installments
                    SET status = 'payment_pending', payment_id = $2
                    WHERE id = ANY($1::uuid[])
                """, inst_ids, p["id"])
            await conn.execute("""
                UPDATE license_obligations
                SET status = 'payment_pending', payment_id = $2, updated_at = NOW()
                WHERE id = ANY($1::uuid[]) AND status IN ('pending', 'overdue')
            """, [a["obligation_id"] for a in allocs if a["ob_status"] != "selected"], p["id"])
        elif p.get("service_request_id"):
            sr = await conn.fetchrow(
                "SELECT status, payment_status FROM service_requests WHERE id = $1",
                p["service_request_id"])
            other = await conn.fetchval("""
                SELECT EXISTS (SELECT 1 FROM service_payments
                               WHERE service_request_id = $1 AND id <> $2
                                 AND status = 'completed')
            """, p["service_request_id"], p["id"])
            if not sr or other or sr["status"] not in (
                    "PAYMENT_PENDING", "PAYMENT_PROCESSING", "EXPIRED"):
                raise ReviewError("REQUEST_PAID_OR_CLOSED_SINCE")

        await conn.execute(
            "UPDATE service_payments SET status = 'processing', updated_at = NOW() WHERE id = $1",
            p["id"])
        p["status"] = "processing"
        done = await cls.complete_payment(conn, p, ev["provider_reference"],
                                          ev["bank_transaction_id"], user_id=user_id)
        if ev["bank_transaction_id"]:
            await conn.execute("""
                UPDATE bank_transactions
                SET status = 'reconciled', service_payment_id = $2,
                    reconciled_at = NOW(), reconciled_by = $3
                WHERE id = $1 AND status = 'unreconciled'
            """, ev["bank_transaction_id"], p["id"], user_id)
        return done

    @classmethod
    async def _resolve_refund(cls, conn, ev, p) -> None:
        """The money must go back to the payer (refund executed by the bank,
        phase F5). A payment still open cannot be honoured: cancelled."""
        if ev["bank_transaction_id"]:
            await conn.execute(
                "UPDATE bank_transactions SET status = 'disputed' WHERE id = $1",
                ev["bank_transaction_id"])
        if p is not None and str(p["status"]) in OPEN_STATUSES:
            await cls._fail_locked(conn, p["id"], "cancelled", reason="gateway_review_refund")

    @staticmethod
    async def _resolve_link(conn, ev, p, user_id) -> None:
        """Money received for another, already completed payment."""
        if ev["bank_transaction_id"] is None:
            raise ReviewError("NO_BANK_TRANSACTION")
        if p is None:
            raise ReviewError("PAYMENT_REQUIRED")
        await GatewayReconciliationService.link_bank_transaction(
            conn, ev["bank_transaction_id"], p, user_id)

    @staticmethod
    async def link_bank_transaction(conn, bank_transaction_id, p: Dict[str, Any],
                                    user_id) -> Dict[str, Any]:
        """Guarded link bank credit ↔ completed payment (caller's tx, payment
        locked): same amount and currency, one credit per payment."""
        bt = await conn.fetchrow(
            "SELECT * FROM bank_transactions WHERE id = $1 FOR UPDATE", bank_transaction_id)
        if bt is None:
            raise LookupError("BANK_TRANSACTION_NOT_FOUND")
        if bt["status"] != "unreconciled":
            raise ReviewError("BANK_TRANSACTION_ALREADY_RECONCILED")
        if str(p["status"]) != "completed":
            raise ReviewError("PAYMENT_NOT_COMPLETED")
        if p.get("bank_transaction_id") is not None:
            raise ReviewError("PAYMENT_ALREADY_LINKED")
        if str(bt["currency"]).upper() != str(p["currency"]).upper():
            raise ReviewError("CURRENCY_MISMATCH")
        if xaf_units(bt["amount"]) is None or xaf_units(bt["amount"]) != xaf_units(p["total_amount"]):
            raise ReviewError("AMOUNT_MISMATCH")
        row = await conn.fetchrow("""
            UPDATE bank_transactions
            SET service_payment_id = $2, status = 'reconciled',
                reconciled_at = NOW(), reconciled_by = $3
            WHERE id = $1
            RETURNING *
        """, bank_transaction_id, p["id"], user_id)
        await conn.execute(
            "UPDATE service_payments SET bank_transaction_id = $2, updated_at = NOW() WHERE id = $1",
            p["id"], bank_transaction_id)
        # A review opened on this credit is closed by the link.
        await conn.execute("""
            UPDATE payment_gateway_events
            SET resolution = 'linked', resolved_by = $2, resolved_at = NOW(),
                resolution_note = COALESCE(resolution_note, 'Vinculado manualmente al pago ' || $3),
                service_payment_id = COALESCE(service_payment_id, $4), updated_at = NOW()
            WHERE bank_transaction_id = $1 AND outcome = 'review' AND resolved_at IS NULL
        """, bank_transaction_id, user_id, str(p["payment_reference"]), p["id"])
        return dict(row)

    # ============================================================ sweep
    @classmethod
    async def sweep(cls, conn, registry=None, limit: int = SWEEP_BATCH) -> Dict[str, int]:
        """Every 15 min: poll open electronic payments (missed webhooks) and
        expire abandoned checkouts. Never cancels on doubt: a payment the
        gateway cannot confirm either way is left for the next run."""
        from app.modules.payments.models.payment import PaymentStatus

        if registry is None:
            from app.modules.payments.services.processors.registry import (
                PaymentProcessorRegistry,
            )
            registry = PaymentProcessorRegistry()

        stats = {"checked": 0, "completed": 0, "expired": 0, "unverified": 0,
                 "batches_checked": 0, "batches_completed": 0, "batches_failed": 0,
                 "batches_unverified": 0}
        rows = await conn.fetch("""
            SELECT sp.id,
                   CASE WHEN sp.gateway_flow = 'push_request' AND sp.expires_at IS NOT NULL
                        THEN sp.expires_at < NOW()
                        ELSE GREATEST(sp.created_at + make_interval(hours => $1),
                                      COALESCE(sp.expires_at, sp.created_at)) < NOW()
                   END AS abandoned
            FROM service_payments sp
            WHERE sp.status IN ('pending', 'processing')
              AND sp.payment_method NOT IN ('cash', 'check')
              -- Batch payments share ONE provider reference held by
              -- batch_requests: polled per BATCH below (F3), never expired
              -- one by one.
              AND sp.batch_id IS NULL
              AND (sp.created_at < NOW() - make_interval(mins => $2)
                   OR (sp.gateway_flow = 'push_request' AND sp.expires_at < NOW()))
              AND NOT EXISTS (
                  SELECT 1 FROM payment_gateway_events e
                  WHERE e.service_payment_id = sp.id
                    AND e.outcome = 'review' AND e.resolved_at IS NULL
              )
            ORDER BY sp.gateway_checked_at NULLS FIRST, sp.created_at
            LIMIT $3
        """, GATEWAY_ABANDON_HOURS, SWEEP_MIN_AGE_MINUTES, limit)

        for r in rows:
            pid = str(r["id"])
            stats["checked"] += 1
            try:
                res = await registry.check_status(conn, pid)
                if res.status == PaymentStatus.COMPLETED:
                    stats["completed"] += 1
                    continue
                if res.error:
                    stats["unverified"] += 1
                    await cls._touch_checked(conn, r["id"])
                    continue
                if res.status != PaymentStatus.PROCESSING:
                    continue  # failed / cancelled by the poll itself
                if r["abandoned"]:
                    if await registry.cancel_payment(conn, pid, "abandoned_checkout"):
                        stats["expired"] += 1
                else:
                    await cls._touch_checked(conn, r["id"])
            except Exception as e:
                stats["unverified"] += 1
                logger.warning(f"Gateway sweep: payment {pid} not handled: {e}")

        # Open electronic batches: ONE provider status call per batch
        # reference, least recently checked first (F3).
        batches = await conn.fetch("""
            SELECT sp.batch_id
            FROM batch_requests br
            JOIN service_payments sp ON sp.batch_id = br.id
            WHERE br.status = 'PAYMENT_PENDING' AND br.gateway_transaction_id IS NOT NULL
              AND sp.status IN ('pending', 'processing')
              AND sp.payment_method NOT IN ('cash', 'check')
            GROUP BY sp.batch_id
            HAVING MIN(sp.created_at) < NOW() - make_interval(mins => $1)
                OR BOOL_OR(sp.gateway_flow = 'push_request' AND sp.expires_at < NOW())
            ORDER BY MIN(sp.gateway_checked_at) NULLS FIRST, MIN(sp.created_at)
            LIMIT $2
        """, SWEEP_MIN_AGE_MINUTES, limit)
        for b in batches:
            stats["batches_checked"] += 1
            try:
                res = await cls.refresh_batch(conn, b["batch_id"], registry, sweep=True)
            except Exception as e:
                res = "unverified"
                logger.warning(f"Gateway sweep: batch {b['batch_id']} not handled: {e}")
            if res == "batch_completed":
                stats["batches_completed"] += 1
            elif res in ("released", "expired"):
                stats["batches_failed"] += 1
            elif res == "unverified":
                stats["batches_unverified"] += 1
        if any(stats.values()):
            logger.info(f"Gateway payment sweep: {stats}")
        return stats

    # ============================================================ batch poll
    @staticmethod
    async def claim_batch_check(conn, batch_id) -> bool:
        """Throttle of the citizen-driven batch refresh: an atomic claim on
        the batch's first open payment (one row, no lock-order risk) — many
        clients polling at once trigger at most one provider call per batch
        every 10 s, as for a single payment."""
        return bool(await conn.fetchval("""
            UPDATE service_payments SET gateway_checked_at = NOW()
            WHERE id = (
                SELECT id FROM service_payments
                WHERE batch_id = $1 AND status IN ('pending', 'processing')
                ORDER BY id LIMIT 1)
              AND created_at < NOW() - INTERVAL '5 seconds'
              AND (gateway_checked_at IS NULL OR gateway_checked_at < NOW() - INTERVAL '10 seconds')
            RETURNING id
        """, batch_id))

    @classmethod
    async def refresh_batch(cls, conn, batch_id, registry=None, *, sweep: bool = False) -> str:
        """Ask the provider that opened an electronic batch for the status of
        its ONE transaction and apply the answer through process_event (the
        same rules as a webhook). Returns the outcome: batch_completed |
        released | review | ignored | pending | expired | unverified | closed.

        Never cancels on doubt: unreachable provider / unknown status → left
        open. A phone request past its deadline that the provider confirms
        still pending is cancelled (citizen refresh and sweep, like a single
        payment); a checkout abandoned past GATEWAY_ABANDON_HOURS (or the
        gateway's own expiry) is cancelled with the provider by the sweep."""
        from app.modules.payments.services.connectors.routing import processor_for_payment

        if registry is None:
            from app.modules.payments.services.processors import payment_processor_registry
            registry = payment_processor_registry
        b = await conn.fetchrow("""
            SELECT br.id, br.gateway_transaction_id, br.gateway_reference,
                   (array_agg(sp.gateway_provider ORDER BY sp.created_at DESC))[1] AS gateway_provider,
                   BOOL_OR(sp.gateway_flow = 'push_request') AS is_push,
                   BOOL_OR(sp.gateway_flow = 'push_request' AND sp.expires_at < NOW()) AS push_expired,
                   (GREATEST(MIN(sp.created_at) + make_interval(hours => $2),
                             COALESCE(MAX(sp.expires_at), MIN(sp.created_at))) < NOW()) AS abandoned
            FROM batch_requests br
            JOIN service_payments sp ON sp.batch_id = br.id
            WHERE br.id = $1 AND br.status = 'PAYMENT_PENDING'
              AND br.gateway_transaction_id IS NOT NULL
              AND sp.status IN ('pending', 'processing')
              AND sp.payment_method NOT IN ('cash', 'check')
            GROUP BY br.id
        """, batch_id, GATEWAY_ABANDON_HOURS)
        if b is None:
            return "closed"
        processor = await processor_for_payment(conn, b["gateway_provider"], registry)
        if processor is None:
            return "unverified"      # provider no longer usable here: never cancel
        ref = str(b["gateway_transaction_id"])
        try:
            gw = await processor.gateway.verify_payment(ref)
        except Exception as e:
            logger.warning(f"Batch {batch_id} status check failed: {type(e).__name__}")
            gw = None
        if gw is None or getattr(gw, "error", None):
            await cls._touch_batch_checked(conn, batch_id)
            return "unverified"

        status = normalize_gateway_status(getattr(gw, "status", None))
        if status in ("succeeded", "failed", "cancelled"):
            out = await cls.process_event(conn, GatewayEvent(
                provider=processor.gateway.bank_code, provider_reference=ref,
                status=status, source="poll",
                merchant_reference=b["gateway_reference"],
                amount=getattr(gw, "amount", None),
                currency=getattr(gw, "currency", None) or "XAF",
                occurred_at=getattr(gw, "paid_at", None),
                raw=getattr(gw, "raw_data", None) or {},
            ))
            return out.outcome
        if status == "pending":
            expire = b["push_expired"] or (sweep and b["abandoned"] and not b["is_push"])
            if expire:
                if not b["push_expired"]:
                    # Abandoned checkout: closed at the provider first; a
                    # refusal / error leaves it for the next run.
                    try:
                        await processor.gateway.cancel_payment(ref, "abandoned_checkout")
                    except Exception as e:
                        logger.warning(f"Batch {batch_id} provider cancel failed: {type(e).__name__}")
                        await cls._touch_batch_checked(conn, batch_id)
                        return "unverified"
                reason = "push_request_expired" if b["push_expired"] else "abandoned_checkout"
                if await cls.expire_batch(conn, batch_id, reason):
                    return "expired"
                return "closed"
        await cls._touch_batch_checked(conn, batch_id)
        return "pending"

    @staticmethod
    async def expire_batch(conn, batch_id, reason: str) -> bool:
        """Cancel the open electronic payment of a batch (own transaction,
        batch locked, PAYMENT_PENDING only — a replay or a concurrent
        completion makes it a no-op)."""
        from app.modules.batch_requests.services.batch_persist_service import (
            BatchPersistService,
        )
        async with conn.transaction():
            await conn.execute("SET LOCAL lock_timeout = '3s'")
            row = await conn.fetchrow(
                "SELECT id FROM batch_requests WHERE id = $1 AND status = 'PAYMENT_PENDING' FOR UPDATE",
                batch_id)
            if row is None:
                return False
            await BatchPersistService.release_batch_payment(conn, batch_id, "cancelled", reason)
            return True

    # ============================================================ poll adapter
    @classmethod
    async def apply_status_check(cls, conn, payment: Dict[str, Any], provider: str,
                                 gw_status) -> Optional[ReconcileOutcome]:
        """Turn a GatewayStatusResponse into an event (no-op when unverifiable)."""
        if getattr(gw_status, "error", None):
            return None
        status = normalize_gateway_status(getattr(gw_status, "status", None))
        ref = getattr(gw_status, "external_id", None) or payment.get("gateway_transaction_id")
        if not ref:
            return None
        if status in ("pending", "unknown"):
            await cls._touch_checked(conn, payment["id"])
            return ReconcileOutcome("ignored", payment_id=payment["id"], detail=f"poll_{status}")
        return await cls.process_event(conn, GatewayEvent(
            provider=provider, provider_reference=str(ref), status=status, source="poll",
            payment_id=payment["id"], merchant_reference=payment.get("payment_reference"),
            amount=getattr(gw_status, "amount", None),
            currency=getattr(gw_status, "currency", None) or "XAF",
            occurred_at=getattr(gw_status, "paid_at", None),
            raw=getattr(gw_status, "raw_data", None) or {},
        ))
