"""
Manual Validation Payment Processor.

Handles payments that require agent validation:
- Cash payments
- Check payments

These payments don't call any external API.
Instead, they create a record in 'pending_agent_review' status
and wait for a Treasury agent to validate.
"""

from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID, uuid4
import json
import asyncpg
from loguru import logger

from app.modules.payments.models.payment import PaymentMethod, PaymentStatus
from app.core.events import EventBus, EventType

from app.modules.payments.services.cash_session_service import (
    CashError,
    CashSessionService,
)
from .base import (
    PaymentProcessorBase,
    ProcessorType,
    PaymentContext,
    PaymentInitResult,
    PaymentStatusResult,
    ALREADY_PROCESSED,
)


# Callback run inside the validation / rejection transaction (phase D).
InTxHook = Callable[[Any, Any], Awaitable[None]]


class ManualValidationProcessor(PaymentProcessorBase):
    """
    Payment processor for manual validation (Cash, Check).

    Flow:
    1. User selects Cash/Check
    2. System creates service_payment with status='pending' and workflow_status='pending_agent_review'
    3. Treasury agent sees it in their dashboard
    4. Agent validates (confirms cash received) or rejects
    5. System updates status and generates receipt
    """

    processor_type = ProcessorType.MANUAL_VALIDATION

    def get_supported_methods(self) -> list[PaymentMethod]:
        """Manual methods ACCEPTED for new payments.

        Cheques are excluded for every licence and service (decision
        2026-12-21): never offered, refused at initiation. The enum value
        stays for history (cash sessions, reports, receipts)."""
        return [PaymentMethod.CASH]

    async def initiate(
        self,
        db: asyncpg.Connection,
        context: PaymentContext
    ) -> PaymentInitResult:
        """
        Initiate a manual validation payment.

        Creates a payment record waiting for agent validation.

        Args:
            db: Database connection
            context: Payment context

        Returns:
            PaymentInitResult indicating payment is awaiting agent validation
        """
        try:
            # 1. Generate payment reference
            payment_reference = self._generate_reference(context)
            payment_id = str(uuid4())

            # 2. Create service_payment record with pending_agent_review status
            await self._create_service_payment(
                db=db,
                payment_id=payment_id,
                context=context,
                payment_reference=payment_reference
            )

            # 3. Get appropriate message based on payment method
            if context.payment_method == PaymentMethod.CASH:
                message = (
                    f"Pago en efectivo registrado. "
                    f"Descargue su comprobante de pago (con código QR) desde su solicitud "
                    f"y preséntelo en la oficina del Tesoro junto con el importe de "
                    f"{context.amount:,.0f} {context.currency}. "
                    f"Referencia: {payment_reference}"
                )
                action_type = "agent_validation_cash"
            else:  # CHECK
                message = (
                    f"Pago con cheque registrado. "
                    f"Descargue su comprobante de pago (con código QR) desde su solicitud "
                    f"y preséntelo en la oficina del Tesoro junto con el cheque por "
                    f"{context.amount:,.0f} {context.currency}. "
                    f"Referencia: {payment_reference}"
                )
                action_type = "agent_validation_check"

            logger.info(
                f"Manual payment initiated: {payment_id} ({context.payment_method.value}) "
                f"for service_request {context.service_request_id}"
            )

            # Publish PAYMENT_MANUAL_PENDING event for notifications and auto-assignment.
            #
            # Bundle workflow special case (P8.2-B1.2): for BUNDLE_PAYMENT we
            # SKIP the publish here because `bundle_workflow_service` now does
            # the auto-assignment INLINE inside its own transaction. Publishing
            # would race: the async handler runs on a separate connection that
            # cannot see the just-INSERTed service_payments row (MVCC), silently
            # fails its UPDATE, and leaves the row assigned_agent_id=NULL.
            # The notification side-effect (email/SMS) still happens later via
            # the usual validation/success events.
            is_bundle = context.workflow_code == "BUNDLE_PAYMENT"
            if is_bundle:
                logger.info(
                    f"Skipping PAYMENT_MANUAL_PENDING publish for bundle "
                    f"payment {payment_id} (inline assignment by bundle_workflow_service)"
                )
            else:
                try:
                    EventBus.publish_nowait(EventType.PAYMENT_MANUAL_PENDING, {
                        "payment_id": payment_id,
                        "user_id": context.user_id,
                        "service_request_id": context.service_request_id,
                        "amount": float(context.amount),
                        "currency": context.currency,
                        "payment_method": context.payment_method.value,
                        "payment_reference": payment_reference,
                        "user_email": context.user_email,
                        "user_phone": context.user_phone,
                        "preferred_language": "es",
                        "treasury_location_id": context.metadata.get("treasury_location_id"),
                        "target_entity_code": context.metadata.get("target_entity_code"),
                    })
                    logger.info(f"PAYMENT_MANUAL_PENDING event published for payment {payment_id}")
                except Exception as e:
                    logger.error(f"Failed to publish PAYMENT_MANUAL_PENDING event: {e}")

            return PaymentInitResult(
                success=True,
                payment_id=payment_id,
                external_reference=payment_reference,
                redirect_url=None,  # No redirect for manual payments
                status=PaymentStatus.PENDING,
                requires_action=True,
                action_type=action_type,
                message_es=message,
                expires_at=None,  # Manual payments don't expire
                metadata={
                    "payment_reference": payment_reference,
                    "payment_method": context.payment_method.value,
                    "requires_agent_validation": True,
                }
            )

        except Exception as e:
            logger.error(f"Error initiating manual payment: {e}")
            return PaymentInitResult(
                success=False,
                payment_id=str(uuid4()),
                status=PaymentStatus.FAILED,
                error=str(e),
                message_es="Error al registrar el pago. Intente nuevamente."
            )

    async def check_status(
        self,
        db: asyncpg.Connection,
        payment_id: str
    ) -> PaymentStatusResult:
        """
        Check manual payment status.

        Checks the local database for current status.
        Manual payments are updated by agents, not by external API.

        Args:
            db: Database connection
            payment_id: Internal payment ID

        Returns:
            PaymentStatusResult with current status
        """
        try:
            payment = await self._get_payment(db, payment_id)
            if not payment:
                return PaymentStatusResult(
                    payment_id=payment_id,
                    status=PaymentStatus.FAILED,
                    error="Payment not found"
                )

            status = PaymentStatus(payment["status"])

            return PaymentStatusResult(
                payment_id=payment_id,
                status=status,
                paid=status == PaymentStatus.COMPLETED,
                paid_at=payment.get("paid_at"),
                amount=payment.get("total_amount"),
                currency=payment.get("currency", "XAF"),
                receipt_number=payment.get("receipt_number"),
                receipt_url=payment.get("receipt_url"),
                validated_by=str(payment.get("validated_by_agent_id")) if payment.get("validated_by_agent_id") else None,
            )

        except Exception as e:
            logger.error(f"Error checking manual payment status: {e}")
            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus.PENDING,
                error=str(e)
            )

    async def validate_payment(
        self,
        db: asyncpg.Connection,
        payment_id: str,
        agent_profile_id: str,
        validation_comment: Optional[str] = None,
        in_tx: Optional[InTxHook] = None,
        allowed_statuses: Tuple[str, ...] = ("pending_agent_review",),
    ) -> PaymentStatusResult:
        """
        Validate a manual payment (called by Treasury agent).

        ``in_tx(conn, updated_row)`` runs INSIDE the validation transaction,
        right after the conditional UPDATE: the caller's audit / outbox /
        statistics commit together with the payment, or not at all.
        ``allowed_statuses`` lets a supervisor process an escalated payment.

        Updates status to completed, generates receipt PDF, and notifies user.

        Args:
            db: Database connection
            payment_id: Internal payment ID
            agent_profile_id: UUID of the agent profile (from agent_profiles table)
            validation_comment: Optional comment from agent

        Returns:
            PaymentStatusResult with updated status
        """
        from app.modules.payments.services.receipt_service import receipt_service

        try:
            # 0. Resolve the underlying user_id from agent_profile_id.
            # IMPORTANT: validated_by_agent_id is a FK to agent_profiles(id)
            # (constraint service_payments_validated_by_agent_profile_id_fkey) —
            # it stores the agent_profile_id, NOT the user_id. We still need
            # the user_id separately for receipt metadata, log messages, and
            # the OMS hook (LicenseService.on_payment_completed expects a
            # users.id). Keep the two IDs explicitly distinct.
            agent_user_id = await db.fetchval(
                "SELECT user_id FROM agent_profiles WHERE id = $1::uuid",
                agent_profile_id
            )
            if not agent_user_id:
                return PaymentStatusResult(
                    payment_id=payment_id,
                    status=PaymentStatus.FAILED,
                    error="Agent profile not found"
                )
            agent_user_id = str(agent_user_id)

            # 1. Get payment with user and service request data
            payment = await self._get_payment(db, payment_id)
            if not payment:
                return PaymentStatusResult(
                    payment_id=payment_id,
                    status=PaymentStatus.FAILED,
                    error="Payment not found"
                )

            # 2. Verify it's pending validation
            if payment["workflow_status"] not in allowed_statuses:
                return PaymentStatusResult(
                    payment_id=payment_id,
                    status=PaymentStatus(payment["status"]),
                    error=f"Payment is not pending validation (status: {payment['workflow_status']})"
                )

            # 3. Update payment status. validated_by_agent_id stores agent_profiles.id
            # (FK to agent_profiles — enforced by
            # service_payments_validated_by_agent_profile_id_fkey).
            #
            # The UPDATE is conditional on the current state and runs in ONE
            # transaction with the service_request / batch updates: two agents
            # (or a double click) racing on the same payment cannot both
            # validate it, nor validate-then-reject it. The loser gets
            # ALREADY_PROCESSED (HTTP 409) and nothing is written.
            paid_at = datetime.now(timezone.utc)
            update_query = """
                UPDATE service_payments
                SET status = 'completed',
                    workflow_status = 'completed',
                    paid_at = $2,
                    validated_by_agent_id = $3::uuid,
                    validated_at = NOW(),
                    validation_comment = $4,
                    claimed_by_agent_id = NULL,
                    claim_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = $1::uuid
                  AND workflow_status::text = ANY($5::text[])
                RETURNING *
            """
            raw_method = payment.get("payment_method")
            method = str(getattr(raw_method, "value", raw_method) or "")
            is_cash = method in ("cash", "check")
            async with db.transaction():
                await db.execute("SET LOCAL lock_timeout = '5s'")
                # Cash module (E2): the validating agent's drawer, locked
                # BEFORE the payment row (lock order session → payment).
                # Refused (423) when the agent must hand over their cash.
                session = None
                if is_cash:
                    session = await CashSessionService.acquire_session(
                        db, UUID(agent_user_id), "counter",
                        method=method,
                        entity_code=payment.get("entity_code"),
                        location_id=payment.get("treasury_location_id"),
                        agent_profile_id=UUID(str(agent_profile_id)),
                    )
                if payment.get("batch_id"):
                    # A batch is paid ONCE at the counter for all its
                    # requests: lock the batch, then all its payments in id
                    # order (lock order session → batch → payments, the
                    # reconciliation's batch → payments): two agents on two
                    # rows of the same batch serialize, the second gets
                    # ALREADY_PROCESSED.
                    await db.execute(
                        "SELECT id FROM batch_requests WHERE id = $1 FOR UPDATE",
                        payment["batch_id"],
                    )
                    await db.fetch(
                        "SELECT id FROM service_payments WHERE batch_id = $1 "
                        "ORDER BY id FOR UPDATE",
                        payment["batch_id"],
                    )
                updated = await db.fetchrow(
                    update_query,
                    payment_id,
                    paid_at,
                    agent_profile_id,
                    validation_comment,
                    list(allowed_statuses),
                )
                if not updated:
                    return PaymentStatusResult(
                        payment_id=payment_id,
                        status=PaymentStatus.PENDING,
                        error="Payment was already processed by another action",
                        error_code=ALREADY_PROCESSED,
                    )
                siblings = await self._sync_request_after_validation(
                    db, payment, paid_at, agent_profile_id
                )
                if session is not None:
                    # The drawer receives what the citizen handed over: this
                    # payment AND every batch sibling completed with it, each
                    # with its own amount (accounting_status set the same way).
                    for row in [updated, *siblings]:
                        await CashSessionService.attach_payment(
                            db, session, row["id"], method,
                            row["total_amount"], UUID(agent_user_id),
                        )
                if in_tx is not None:
                    # Any exception here rolls the whole validation back.
                    await in_tx(db, updated)

            # 4. Official REC receipt (after commit: slow I/O must not hold row
            # locks; the payment is already durably validated). Shared with the
            # field-cash reconciliation path; never raises for a PDF failure.
            receipt_number = receipt_url = receipt_pdf_bytes = None
            try:
                receipt = await receipt_service.issue_receipt_for_validated_payment(
                    db, payment_id, agent_profile_id, paid_at,
                )
                receipt_number = receipt["receipt_number"]
                receipt_url = receipt["receipt_url"]
                receipt_pdf_bytes = receipt["pdf_bytes"]
            except Exception as e:
                logger.error(f"Receipt issuance failed for validated payment {payment_id}: {e}")
            # Each batch sibling is an official payment of its own request:
            # same receipt path (idempotent, never raises for a PDF failure).
            for sib in siblings:
                try:
                    await receipt_service.issue_receipt_for_validated_payment(
                        db, str(sib["id"]), agent_profile_id, paid_at,
                    )
                except Exception as e:
                    logger.error(f"Receipt issuance failed for batch payment {sib['id']}: {e}")

            # Note: notification event is published by admin_routes.validate_payment()
            # (PAYMENT_CASH_VALIDATED) — do NOT publish here to avoid duplicate emails.

            logger.info(
                f"Manual payment {payment_id} validated by user {agent_user_id} "
                f"(profile {agent_profile_id}). Receipt: {receipt_number}"
            )
            return await self._after_validation(
                db, payment_id, updated, agent_user_id,
                receipt_number, receipt_url, receipt_pdf_bytes,
            )

        except CashError as e:
            # Coded refusal (blocked drawer…): nothing was written.
            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus.PENDING,
                error=str(e),
                error_code=e.code,
            )
        except Exception as e:
            logger.error(f"Error validating manual payment: {e}")
            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus.PENDING,
                error=str(e)
            )

    async def _sync_request_after_validation(
        self,
        db: asyncpg.Connection,
        payment,
        paid_at: datetime,
        agent_profile_id: Optional[str],
    ) -> List[Dict[str, Any]]:
        """Propagate a validated payment to its service request / batch.

        Runs inside the caller's transaction so the payment and its request
        never disagree. Returns the batch siblings completed with it
        ({id, total_amount, payment_method}; empty outside a batch).
        """
        # 6b. Update service_requests to keep tables in sync.
        # For bundles: only transition to PAID when ALL splits are completed.
        # A single split validation should not mark the whole SR as PAID.
        sr_id = payment["service_request_id"]
        sr_wf = await db.fetchval(
            "SELECT workflow_code FROM service_requests WHERE id = $1", sr_id
        )
        if sr_wf == "BUNDLE_PAYMENT":
            # Check if all sibling splits are now completed
            # A rejected/expired/cancelled split will never complete: it must
            # not keep the request in PAYMENT_PROCESSING forever (its
            # obligations were released and can be paid in a new request).
            pending_splits = await db.fetchval("""
                SELECT COUNT(*) FROM service_payments
                WHERE service_request_id = $1
                  AND workflow_status != 'completed'
                  AND status IN ('pending', 'processing')
                  AND workflow_status::text NOT IN (
                      'rejected_by_agent', 'cancelled_by_user',
                      'cancelled_by_agent', 'expired'
                  )
            """, sr_id)
            if pending_splits == 0:
                await db.execute("""
                    UPDATE service_requests
                    SET payment_status = 'completed', status = 'PAID',
                        paid_at = $2, updated_at = NOW()
                    WHERE id = $1
                """, sr_id, paid_at)
                logger.info(f"Bundle SR {sr_id}: all splits completed → PAID")
            else:
                logger.info(
                    f"Bundle SR {sr_id}: split validated, {pending_splits} "
                    f"splits remaining → stays PAYMENT_PROCESSING"
                )
        else:
            # Non-bundle: single payment → direct transition to PAID
            await db.execute("""
                UPDATE service_requests
                SET payment_status = 'completed', status = 'PAID',
                    paid_at = $2, updated_at = NOW()
                WHERE id = $1
            """, sr_id, paid_at)
            logger.info(f"SR {sr_id}: payment validated → PAID")

        # 6c. Batch fan-out: if this payment belongs to a batch,
        # update ALL sibling payments and service_requests to PAID.
        # No swallowing savepoint (F3): the siblings are paid by the same
        # money as this payment — a fan-out failure rolls the whole
        # validation back instead of leaving the batch half paid.
        if payment.get("batch_id"):
            from app.modules.batch_requests.services.batch_persist_service import (
                BatchPersistService,
            )
            fan_result = await BatchPersistService.fan_out_batch_completion(
                db=db,
                batch_id=payment["batch_id"],
                paid_at=paid_at,
                agent_profile_id=agent_profile_id,
            )
            logger.info(
                f"Batch fan-out for batch {payment['batch_id']}: "
                f"payments={fan_result['payments_updated']}, "
                f"requests={fan_result['requests_updated']}"
            )
            return fan_result.get("payments", [])
        return []

    # Public name: the gateway reconciliation (phase F1) completes electronic
    # payments with exactly the same request / bundle / batch propagation.
    sync_request_after_payment = _sync_request_after_validation

    async def _after_validation(
        self,
        db: asyncpg.Connection,
        payment_id: str,
        updated,
        agent_user_id: Optional[str],
        receipt_number: Optional[str],
        receipt_url: Optional[str],
        receipt_pdf_bytes: Optional[bytes],
    ) -> PaymentStatusResult:
        """Post-commit side effects of a validation, then the result."""
        # 5. OMS hook: if this payment has fee_type, route linked obligations
        try:
            from app.modules.fiscal_services.services.license_service import (
                LicenseService,
            )
            await LicenseService.on_payment_completed(
                db, payment_id, user_id=UUID(agent_user_id) if agent_user_id else None,
            )
        except Exception as e:
            logger.error(
                f"OMS hook failed for payment {payment_id}: {e}",
                exc_info=True,
            )

        return PaymentStatusResult(
            payment_id=payment_id,
            status=PaymentStatus.COMPLETED,
            paid=True,
            paid_at=updated["paid_at"],
            amount=updated["total_amount"],
            currency=updated["currency"],
            receipt_number=receipt_number,
            receipt_url=receipt_url,
            receipt_pdf_bytes=receipt_pdf_bytes,
            validated_by=agent_user_id,
        )

    async def reject_payment(
        self,
        db: asyncpg.Connection,
        payment_id: str,
        agent_profile_id: str,
        rejection_reason: str,
        in_tx: Optional[InTxHook] = None,
        allowed_statuses: Tuple[str, ...] = ("pending_agent_review",),
    ) -> PaymentStatusResult:
        """
        Reject a manual payment (called by Treasury agent).

        The conditional UPDATE and ``in_tx(conn, updated_row)`` (audit,
        assignment closing) commit in ONE transaction.

        Args:
            db: Database connection
            payment_id: Internal payment ID
            agent_profile_id: UUID of the agent profile (from agent_profiles table)
            rejection_reason: Reason for rejection

        Returns:
            PaymentStatusResult with updated status
        """
        try:
            # Resolve underlying user_id for logging/notifications only —
            # the validated_by_agent_id column is a FK to agent_profiles(id)
            # and receives agent_profile_id directly (see validate_payment).
            agent_user_id = await db.fetchval(
                "SELECT user_id FROM agent_profiles WHERE id = $1::uuid",
                agent_profile_id
            )
            agent_user_id = str(agent_user_id) if agent_user_id else None

            # Notification is published by the route (admin_routes), not here.
            payment = await self._get_payment(db, payment_id)

            query = """
                UPDATE service_payments
                SET status = 'failed',
                    workflow_status = 'rejected_by_agent',
                    validated_by_agent_id = $2::uuid,
                    validated_at = NOW(),
                    validation_comment = $3,
                    claimed_by_agent_id = NULL,
                    claim_expires_at = NULL,
                    updated_at = NOW()
                WHERE id = $1::uuid
                  AND workflow_status::text = ANY($4::text[])
                RETURNING *
            """
            async with db.transaction():
                await db.execute("SET LOCAL lock_timeout = '5s'")
                updated = await db.fetchrow(
                    query,
                    payment_id,
                    agent_profile_id,
                    rejection_reason,
                    list(allowed_statuses),
                )
                if updated:
                    # L1: a rejected split gives its licence obligations
                    # back (payable again) in the same transaction.
                    from app.modules.fiscal_services.services.license_service import (
                        LicenseService,
                    )
                    await LicenseService.release_payment_obligations(
                        db, payment_id, reason="rejected_by_agent",
                    )
                if updated and in_tx is not None:
                    await in_tx(db, updated)

            if not updated:
                if not payment:
                    return PaymentStatusResult(
                        payment_id=payment_id,
                        status=PaymentStatus.FAILED,
                        error="Payment not found",
                        error_code="NOT_FOUND",
                    )
                # Same guard as validate_payment: a concurrent action won.
                return PaymentStatusResult(
                    payment_id=payment_id,
                    status=PaymentStatus.PENDING,
                    error="Payment was already processed by another action",
                    error_code=ALREADY_PROCESSED,
                )

            # Note: notification event is published by admin_routes.reject_payment()
            # (PAYMENT_CASH_REJECTED) — do NOT publish here to avoid duplicate emails.

            logger.info(
                f"Manual payment {payment_id} rejected by user {agent_user_id} "
                f"(profile {agent_profile_id}). Reason: {rejection_reason}"
            )

            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus.FAILED,
                paid=False,
                error=rejection_reason,
                validated_by=agent_user_id,
            )

        except Exception as e:
            logger.error(f"Error rejecting manual payment: {e}")
            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus.PENDING,
                error=str(e)
            )

    # === Private Helper Methods ===

    def _generate_reference(self, context: PaymentContext) -> str:
        """Generate unique payment reference for manual payment."""
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        short_id = str(uuid4())[:8].upper()
        method_prefix = "CSH" if context.payment_method == PaymentMethod.CASH else "CHK"
        return f"{method_prefix}-{timestamp}-{short_id}"

    async def _create_service_payment(
        self,
        db: asyncpg.Connection,
        payment_id: str,
        context: PaymentContext,
        payment_reference: str
    ) -> None:
        """Create service_payment record for manual validation."""
        # Serialize tariff_breakdown for calculation_details
        calculation_details = None
        if context.tariff_breakdown:
            calculation_details = json.dumps(context.tariff_breakdown)

        # Use total from tariff_breakdown if available
        total_amount = context.get_total_amount()
        base_amount = context.amount  # Original amount before supplements

        if context.tariff_breakdown:
            base_amount = Decimal(str(context.tariff_breakdown.get('base_amount', context.amount)))

        # fiscal_service_code column removed in migration 041
        # All payments now link via service_request_id

        # Shared counter queue (phase D): collecting entity and expected
        # counter are written WITH the row. The post-commit event handler
        # runs on another connection and must not be the only writer
        # (MVCC race observed with bundles, P8.2-B1.2).
        from app.modules.payments.handlers.payment_assignment_handler import (
            PaymentAssignmentHandler,
            resolve_treasury_location,
        )
        metadata = context.metadata or {}
        collecting_entity = (
            metadata.get("target_entity_code")
            or PaymentAssignmentHandler.DEFAULT_VALIDATOR_ENTITY_CODE
        )
        counter = metadata.get("treasury_location_id") or await resolve_treasury_location(
            db, context.service_request_id, collecting_entity,
        )

        query = """
            INSERT INTO service_payments (
                id, payment_reference, user_id, service_request_id,
                payment_type, payment_method, base_amount, total_amount, currency,
                calculation_details,
                status, workflow_status, requires_agent_validation,
                sla_target_date, entity_code, treasury_location_id,
                created_at, updated_at
            ) VALUES (
                $1::uuid, $2, $3::uuid, $4::uuid,
                'full', $5, $6, $7, $8,
                $9::jsonb,
                'pending', 'pending_agent_review', true,
                NOW() + INTERVAL '48 hours', $10, $11::uuid,
                NOW(), NOW()
            )
        """
        await db.execute(
            query,
            payment_id,
            payment_reference,
            context.user_id,
            context.service_request_id,
            context.payment_method.value,
            base_amount,
            total_amount,
            context.currency,
            calculation_details,
            collecting_entity,
            counter,
        )

    async def _get_payment(
        self,
        db: asyncpg.Connection,
        payment_id: str
    ) -> Optional[dict]:
        """Get payment record from database."""
        query = """SELECT * FROM service_payments WHERE id = $1::uuid"""
        return await db.fetchrow(query, payment_id)


# Singleton instance
manual_processor = ManualValidationProcessor()
