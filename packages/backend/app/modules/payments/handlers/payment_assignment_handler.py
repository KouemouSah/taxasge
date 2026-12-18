"""
Payment Assignment Event Handler
================================
Routes manual payments (Cash/Check) to the SHARED counter queue of their
collecting entity (phase D, migration 345).

Before 2026-12-18 each payment was pushed to one named agent; the citizen
walks into the counter of their choice, so the agent present did not see it.
Now the handler only records:
- the collecting entity (service_payments.entity_code), and
- the expected counter (service_payments.treasury_location_id, main office
  first, same city as the request) — a queue FILTER, not an assignment.
Agents take the payment at the counter (payment_queue_service.claim).

@module payments/handlers/payment_assignment_handler
"""

import logging
from typing import Optional

from app.core.events import EventBus, EventType, EventPayload
from app.database.connection import get_db_connection, release_db_connection

logger = logging.getLogger(__name__)


async def resolve_treasury_location(conn, service_request_id, entity_code: str) -> Optional[str]:
    """Counter of `entity_code` in the request's city: main office first,
    deterministic order. None when the city has no counter (the payment is
    then visible at every counter of the entity)."""
    if not service_request_id:
        return None
    location = await conn.fetchval("""
        SELECT tel.id
        FROM service_requests sr
        JOIN entity_locations sr_el ON sr_el.id = sr.entity_location_id
        JOIN entity_locations tel ON tel.city_id = sr_el.city_id
            AND tel.entity_code = $2
            AND tel.is_active = true
        WHERE sr.id = $1::uuid
        ORDER BY tel.is_main_office DESC NULLS LAST, tel.id
        LIMIT 1
    """, str(service_request_id), entity_code)
    return str(location) if location else None


class PaymentAssignmentHandler:
    """
    Event handler that routes manual payments to their entity's shared queue.

    This handler listens to:
    - PAYMENT_MANUAL_PENDING: Triggered when Cash/Check payment is created

    When triggered:
    - Uses target_entity_code from the payload if present (bundle flow:
      TESORO / AYUNTAMIENTO / CAMARA_COMERCIO per obligation group)
    - Falls back to TESORO for legacy non-bundle manual payments where the
      producer does not propagate target_entity_code
    - Records the expected counter (treasury_location_id); no named agent
    """

    # Fallback for legacy non-bundle manual payments that do not propagate
    # their validator entity in the event payload. Bundle flows MUST pass
    # target_entity_code via context.metadata to avoid misrouting municipal
    # and chamber payments to the Treasury queue.
    DEFAULT_VALIDATOR_ENTITY_CODE = "TESORO"

    def __init__(self):
        """Initialize the payment assignment handler."""
        self._registered = False
        logger.info("PaymentAssignmentHandler initialized")

    def register(self) -> None:
        """
        Register event handlers with the EventBus.
        Should be called once at application startup.
        """
        if self._registered:
            logger.warning("PaymentAssignmentHandler already registered")
            return

        # Subscribe to manual payment pending event
        EventBus.subscribe(EventType.PAYMENT_MANUAL_PENDING, self.handle_manual_payment_pending)
        logger.info("PaymentAssignmentHandler: registered for PAYMENT_MANUAL_PENDING")

        self._registered = True

    async def handle_manual_payment_pending(self, payload: EventPayload) -> None:
        """
        Handle PAYMENT_MANUAL_PENDING event.

        When a manual payment is created: record its collecting entity and
        expected counter so it appears in that entity's shared queue.

        Args:
            payload: Event payload containing:
                - payment_id: UUID of the payment
                - service_request_id: UUID of the service request
                - user_id: User who made the payment
                - amount: Payment amount
                - payment_method: 'cash' or 'check'
        """
        payment_id = payload.get("payment_id")
        service_request_id = payload.get("service_request_id")
        payment_method = payload.get("payment_method", "unknown")
        amount = payload.get("amount", 0)
        target_entity_code = (
            payload.get("target_entity_code")
            or self.DEFAULT_VALIDATOR_ENTITY_CODE
        )

        if not payment_id:
            logger.warning(
                f"PAYMENT_MANUAL_PENDING event missing payment_id: {payload}"
            )
            return

        logger.info(
            f"Processing PAYMENT_MANUAL_PENDING for payment={payment_id}, "
            f"service_request={service_request_id}, method={payment_method}, "
            f"amount={amount}, target_entity={target_entity_code}"
        )

        conn = None
        try:
            conn = await get_db_connection()

            # Counter: explicit (bundle / batch payload) > same-city counter.
            target_location_id = payload.get("treasury_location_id") or (
                await resolve_treasury_location(conn, service_request_id, target_entity_code)
            )

            # entity_code must reflect the COLLECTING entity (TESORO,
            # AYUNTAMIENTO, CAMARA_COMERCIO), not the workflow entity — the
            # shared queue and the dashboards filter on it. No named agent:
            # the payment waits in the entity's shared queue.
            await conn.execute("""
                UPDATE service_payments
                SET entity_code = $2,
                    treasury_location_id = COALESCE(treasury_location_id, $3::uuid),
                    updated_at = NOW()
                WHERE id = $1::uuid
                  AND workflow_status = 'pending_agent_review'
            """, str(payment_id), target_entity_code, target_location_id)

            logger.info(
                f"Payment {payment_id} queued for {target_entity_code} "
                f"(counter: {target_location_id or 'any'})"
            )

        except Exception as e:
            logger.error(
                f"Failed to queue payment {payment_id} for its counter: {e}",
                exc_info=True
            )
        finally:
            if conn:
                await release_db_connection(conn)


# Global handler instance
_handler: Optional[PaymentAssignmentHandler] = None


def register_payment_assignment_handlers() -> PaymentAssignmentHandler:
    """
    Register payment assignment handlers with the EventBus.
    Should be called once at application startup.

    Returns:
        The registered PaymentAssignmentHandler instance
    """
    global _handler
    if _handler is None:
        _handler = PaymentAssignmentHandler()
        _handler.register()
    return _handler
