"""
Payment Processor Registry.

Central registry that maps payment methods to their appropriate processors.
Supports multiple bank gateways with priority routing.

Architecture (F6b):
    _processors: manual methods (cash/check) → ManualProcessor
    _gateways:   bank_code → gateway processor (registered when its
                 credentials exist; webhook dispatch)
    Electronic methods are routed by payment_method_routes (DB): the first
    READY provider by priority, or the provider chosen by the payer for
    wallets. service_payments.gateway_provider remembers who served a
    payment; status, cancellation and the sweep always go back to it.
"""

from typing import Optional, Dict, List
import asyncpg
from loguru import logger

from app.modules.payments.models.payment import PaymentMethod, PaymentStatus

from .base import (
    PaymentProcessorBase,
    PaymentContext,
    PaymentInitResult,
    PaymentStatusResult,
)
from .bange_processor import bange_processor
from .manual_processor import manual_processor


class PaymentProcessorRegistry:
    """
    Registry for payment processors.

    Routes payment operations to the appropriate processor
    based on payment method.

    Multi-gateway support:
    - Multiple gateways can be registered
    - Each payment method maps to exactly one processor (primary)
    - Gateways are also indexed by bank_code for webhook dispatch

    Usage:
        registry = PaymentProcessorRegistry()
        result = await registry.initiate_payment(db, context)

        # Webhook dispatch
        processor = registry.get_gateway_by_bank_code("ECOBANK")
    """

    def __init__(self):
        # PaymentMethod → processor (for payment initiation)
        self._processors: Dict[PaymentMethod, PaymentProcessorBase] = {}
        # bank_code → GatewayProcessor (for webhook dispatch)
        self._gateways: Dict[str, PaymentProcessorBase] = {}
        self._register_default_processors()

    def _register_default_processors(self) -> None:
        """Register default payment processors."""
        # BANGE in the gateway index (webhook dispatch). Whether it serves a
        # method is decided by payment_method_routes, never by default.
        self._gateways["BANGE"] = bange_processor

        # Manual processor for cash/check
        for method in manual_processor.get_supported_methods():
            self._processors[method] = manual_processor

        # Try to register additional gateways from config
        self._register_configured_gateways()

        logger.info(
            f"PaymentProcessorRegistry initialized with {len(self._processors)} methods: "
            f"{[m.value for m in self._processors.keys()]}"
        )
        if len(self._gateways) > 1:
            logger.info(
                f"  Gateways registered: {list(self._gateways.keys())}"
            )

    def _register_configured_gateways(self) -> None:
        """
        Register additional gateways based on configuration.

        Checks for configured credentials and registers gateways
        that have valid credentials. Uses GatewayProcessor wrapper.
        """
        try:
            from app.config import get_settings
            settings = get_settings()

            # Ecobank: register if credentials are configured
            ecobank_client_id = getattr(settings, "ECOBANK_CLIENT_ID", None)
            if ecobank_client_id:
                try:
                    from app.modules.payments.services.gateways.ecobank_gateway import (
                        EcobankGateway,
                    )
                    from .gateway_processor import GatewayProcessor

                    ecobank_gateway = EcobankGateway()
                    ecobank_processor = GatewayProcessor(ecobank_gateway)

                    # Gateway index (webhook dispatch); routing is in the DB.
                    self._gateways["ECOBANK"] = ecobank_processor
                    logger.info("Ecobank gateway registered successfully")
                except ImportError:
                    logger.debug(
                        "EcobankGateway not yet implemented, skipping"
                    )
                except Exception as e:
                    logger.warning(f"Failed to register Ecobank gateway: {e}")

            # MPGS (Mastercard): register if merchant ID is configured
            mpgs_merchant_id = getattr(settings, "MPGS_MERCHANT_ID", None)
            if mpgs_merchant_id:
                try:
                    from app.modules.payments.services.gateways.mastercard_gateway import (
                        MastercardGateway,
                    )
                    from .gateway_processor import GatewayProcessor as GwProc

                    mpgs_gateway = MastercardGateway()
                    mpgs_processor = GwProc(mpgs_gateway)

                    # Gateway index (webhook dispatch); routing is in the DB.
                    self._gateways["ECOBANK_MPGS"] = mpgs_processor
                    logger.info("MPGS (Mastercard) gateway registered successfully")
                except ImportError:
                    logger.debug(
                        "MastercardGateway not available, skipping"
                    )
                except Exception as e:
                    logger.warning(f"Failed to register MPGS gateway: {e}")

            self._register_simulator(settings)

        except Exception as e:
            logger.warning(f"Error registering additional gateways: {e}")

    def _register_simulator(self, settings) -> None:
        """Signed simulator (F6): never in production, only when enabled AND
        its secret exists. It serves a method only through its DB routes."""
        if settings.ENVIRONMENT == "production" or not getattr(settings, "PAYMENT_SIMULATOR_ENABLED", False):
            return
        if not getattr(settings, "PAYMENT_SIMULATOR_SECRET", None):
            logger.warning("PAYMENT_SIMULATOR_ENABLED without PAYMENT_SIMULATOR_SECRET: simulator not registered")
            return
        from app.modules.payments.services.connectors.simulator import SimulatorGateway
        from .gateway_processor import GatewayProcessor

        sim_processor = GatewayProcessor(SimulatorGateway())
        self._gateways["SIMULATOR"] = sim_processor
        logger.info("Payment SIMULATOR gateway registered (non-production)")

    def register_gateway(self, gateway_processor: PaymentProcessorBase, bank_code: str) -> None:
        """Register a gateway processor for webhook dispatch. Which methods
        it serves is decided by payment_method_routes (DB)."""
        self._gateways[bank_code.upper()] = gateway_processor
        logger.info(f"Registered gateway: {bank_code}")

    def get_processor(self, method: PaymentMethod) -> Optional[PaymentProcessorBase]:
        """Processor of a MANUAL method (cash/check). Electronic methods are
        routed per payment (resolve via payment_method_routes)."""
        return self._processors.get(method)

    def get_gateway_by_bank_code(
        self, bank_code: str
    ) -> Optional[PaymentProcessorBase]:
        """Gateway processor by bank code (webhook dispatch /webhooks/{code})."""
        return self._gateways.get(bank_code.upper())

    def get_registered_gateways(self) -> Dict[str, PaymentProcessorBase]:
        """Get all registered gateway processors."""
        return dict(self._gateways)

    def method_info(self, method: PaymentMethod, providers: Optional[List[Dict]] = None) -> Dict:
        """Citizen-facing description of a method. `providers` = ready routes
        (electronic methods): the client lets the payer choose a wallet when
        there are several, and shows the matching approval screen."""
        manual = method.value in ("cash", "check")
        providers = providers or []
        flows = {p["flow"] for p in providers}
        first = providers[0] if providers else None
        return {
            "code": method.value,
            "label_es": self._get_method_label_es(method),
            "label_en": self._get_method_label_en(method),
            "label_fr": self._get_method_label_fr(method),
            "processor_type": "manual" if manual else "gateway_api",
            "requires_phone": "push_request" in flows,
            "requires_redirect": not manual and flows == {"redirect"},
            "requires_agent_validation": manual,
            "providers": providers,
            "requires_provider_choice": len(providers) > 1 and flows != {"redirect"},
            "bank_code": first["code"] if first and len(providers) == 1 else None,
            "bank_name": first["name"] if first and len(providers) == 1 else None,
        }

    def accepts_manual(self, method: PaymentMethod) -> bool:
        """True when a manual method may be used for a NEW payment (flows
        that queue counter payments without initiate_payment, e.g. batches)."""
        return method in self._processors

    def get_methods_info(self) -> List[Dict]:
        """Manual methods only (no DB). Citizen screens use
        provider_service.citizen_methods_info, which adds ready routes."""
        return [self.method_info(m) for m in self._processors]

    async def initiate_payment(
        self,
        db: asyncpg.Connection,
        context: PaymentContext
    ) -> PaymentInitResult:
        """Initiate a payment.

        Manual methods → ManualProcessor. Electronic methods → the ready
        providers of payment_method_routes, in priority order (or the one
        chosen by the payer). A failed bank checkout (redirect flow) falls
        back to the next ready provider; a wallet never falls back to
        another wallet (the phone number belongs to one operator).
        """
        method = context.payment_method
        if method.value in ("cash", "check"):
            processor = self._processors.get(method)
            if processor is None:
                return self._unavailable(method, "METHOD_NOT_AVAILABLE")
            return await processor.initiate(db, context)

        from app.modules.payments.services.connectors.base import ProviderNotConfigured
        from app.modules.payments.services.connectors.routing import (
            RoutingError,
            build_route_processor,
            resolve_routes,
        )
        try:
            routes = await resolve_routes(db, method.value, context.provider_code, self)
        except RoutingError as e:
            return self._unavailable(method, str(e))

        result: Optional[PaymentInitResult] = None
        for route in routes:
            try:
                processor, provider_code = build_route_processor(route, self)
            except ProviderNotConfigured as e:
                logger.warning(f"Payment route {method.value}->{route.code} skipped: {e}")
                continue
            context.route = route
            logger.info(
                f"Initiating {method.value} payment via {provider_code} ({route.flow}) "
                f"for service_request {context.service_request_id}"
            )
            result = await processor.initiate(db, context)
            await self._record_provider(db, result.payment_id, provider_code, route.flow)
            if result.success or route.flow != "redirect" or result.error == "PHONE_INVALID":
                break
            logger.warning(f"Provider {provider_code} failed ({result.error}); trying the next ready route")
        return result or self._unavailable(method, "METHOD_NOT_AVAILABLE")

    @staticmethod
    def _unavailable(method: PaymentMethod, code: str) -> PaymentInitResult:
        from app.modules.payments.services.connectors.routing import ROUTING_MESSAGES_ES
        return PaymentInitResult(
            success=False, payment_id="", status=PaymentStatus.FAILED, error=code,
            message_es=ROUTING_MESSAGES_ES.get(code, f"Método de pago no soportado: {method.value}"),
        )

    @staticmethod
    async def _record_provider(db, payment_id: str, provider_code: str, flow: str) -> None:
        """The provider that served a payment, for status/cancel/sweep."""
        if not payment_id:
            return
        try:
            await db.execute("""
                UPDATE service_payments SET gateway_provider = $2, gateway_flow = $3
                WHERE id = $1::uuid AND gateway_provider IS NULL
            """, payment_id, provider_code, flow)
        except (asyncpg.DataError, ValueError):
            return  # payment_id was not a stored payment (failure before insert)

    async def _processor_for(self, db, payment) -> Optional[PaymentProcessorBase]:
        method = PaymentMethod(payment["payment_method"])
        if method.value in ("cash", "check"):
            return self._processors.get(method)
        from app.modules.payments.services.connectors.routing import processor_for_payment
        return await processor_for_payment(db, payment["gateway_provider"], self)

    async def check_status(
        self,
        db: asyncpg.Connection,
        payment_id: str,
        payment_method: Optional[PaymentMethod] = None
    ) -> PaymentStatusResult:
        """Payment status, asked to the provider that opened the payment."""
        payment = await self._get_payment_method(db, payment_id)
        if not payment:
            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus.FAILED,
                error="Payment not found",
            )
        processor = await self._processor_for(db, payment)
        if not processor:
            # Provider no longer usable here: unverifiable, never "failed"
            # (the sweep must not cancel on doubt).
            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus(payment["status"]),
                error="PROVIDER_UNAVAILABLE",
            )
        return await processor.check_status(db, payment_id)

    async def refresh_open_payment(self, db, service_request_id) -> Optional[Dict]:
        """Latest electronic payment of a request, re-checked with its
        provider when still open (the citizen's waiting screen polls this).
        Throttled per payment by an atomic claim on gateway_checked_at, so
        many clients polling at once trigger at most one provider call per
        payment every 10 s."""
        sql = """
            SELECT id, status::text AS status, gateway_provider, gateway_flow, expires_at,
                   payment_reference, batch_id
            FROM service_payments
            WHERE service_request_id = $1::uuid AND payment_method NOT IN ('cash', 'check')
            ORDER BY created_at DESC LIMIT 1
        """
        row = await db.fetchrow(sql, str(service_request_id))
        if row is None or row["status"] not in ("pending", "processing"):
            return dict(row) if row else None
        if row.get("batch_id") is not None:
            # A batch is paid with ONE provider transaction stored on
            # batch_requests: refresh the BATCH (one provider call for all its
            # payments, same throttle), never this payment alone (F3).
            await self.refresh_open_batch(db, row["batch_id"])
            row = await db.fetchrow(sql, str(service_request_id))
            return dict(row) if row else None
        claimed = await db.fetchval("""
            UPDATE service_payments SET gateway_checked_at = NOW()
            WHERE id = $1 AND created_at < NOW() - INTERVAL '5 seconds'
              AND (gateway_checked_at IS NULL OR gateway_checked_at < NOW() - INTERVAL '10 seconds')
            RETURNING id
        """, row["id"])
        if claimed:
            try:
                await self.check_status(db, str(row["id"]))
            except Exception as e:  # the screen keeps polling; the sweep retries
                logger.warning(f"Payment {row['id']} status refresh failed: {type(e).__name__}")
            row = await db.fetchrow(sql, str(service_request_id))
        return dict(row) if row else None

    async def refresh_open_batch(self, db, batch_id) -> Optional[str]:
        """Throttled provider re-check of an open electronic batch (waiting
        screens). None when the claim was lost (checked < 10 s ago) — the
        caller reads the current state; else the refresh outcome."""
        from app.modules.payments.services.gateway_reconciliation_service import (
            GatewayReconciliationService,
        )
        if not await GatewayReconciliationService.claim_batch_check(db, batch_id):
            return None
        try:
            return await GatewayReconciliationService.refresh_batch(db, batch_id, self)
        except Exception as e:  # the screen keeps polling; the sweep retries
            logger.warning(f"Batch {batch_id} status refresh failed: {type(e).__name__}")
            return "unverified"

    async def cancel_payment(
        self,
        db: asyncpg.Connection,
        payment_id: str,
        reason: Optional[str] = None
    ) -> bool:
        """Cancel a pending payment (through the provider that opened it)."""
        payment = await self._get_payment_method(db, payment_id)
        if not payment:
            return False
        processor = await self._processor_for(db, payment)
        if not processor:
            return False
        return await processor.cancel(db, payment_id, reason)

    # === Agent Validation Methods (for manual payments) ===

    async def validate_manual_payment(
        self,
        db: asyncpg.Connection,
        payment_id: str,
        agent_profile_id: str,
        comment: Optional[str] = None,
        in_tx=None,
        allowed_statuses: tuple = ("pending_agent_review",),
    ) -> PaymentStatusResult:
        """
        Validate a manual payment (cash/check).
        Called by Treasury agent when they confirm receipt.
        """
        payment = await self._get_payment_method(db, payment_id)
        if not payment:
            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus.FAILED,
                error="Payment not found",
            )

        method = PaymentMethod(payment["payment_method"])
        if method not in [PaymentMethod.CASH, PaymentMethod.CHECK]:
            return PaymentStatusResult(
                payment_id=payment_id,
                status=PaymentStatus.FAILED,
                error="Payment method does not require manual validation",
            )

        return await manual_processor.validate_payment(
            db, payment_id, agent_profile_id, comment,
            in_tx=in_tx, allowed_statuses=allowed_statuses,
        )

    async def reject_manual_payment(
        self,
        db: asyncpg.Connection,
        payment_id: str,
        agent_profile_id: str,
        reason: str,
        in_tx=None,
        allowed_statuses: tuple = ("pending_agent_review",),
    ) -> PaymentStatusResult:
        """
        Reject a manual payment (cash/check).
        Called by Treasury agent when they reject a payment.
        """
        return await manual_processor.reject_payment(
            db, payment_id, agent_profile_id, reason,
            in_tx=in_tx, allowed_statuses=allowed_statuses,
        )

    # === Private Helper Methods ===

    async def _get_payment_method(
        self,
        db: asyncpg.Connection,
        payment_id: str
    ) -> Optional[dict]:
        """Get payment record with method from database."""
        query = """
            SELECT id, payment_method, status, gateway_provider
            FROM service_payments
            WHERE id = $1::uuid
        """
        return await db.fetchrow(query, payment_id)

    def _get_method_label_es(self, method: PaymentMethod) -> str:
        labels = {
            PaymentMethod.MOBILE_MONEY: "Dinero Móvil",
            PaymentMethod.CARD: "Tarjeta Bancaria",
            PaymentMethod.BANK_TRANSFER: "Transferencia Bancaria",
            PaymentMethod.CASH: "Efectivo",
            PaymentMethod.CHECK: "Cheque",
        }
        return labels.get(method, method.value)

    def _get_method_label_en(self, method: PaymentMethod) -> str:
        labels = {
            PaymentMethod.MOBILE_MONEY: "Mobile Money",
            PaymentMethod.CARD: "Bank Card",
            PaymentMethod.BANK_TRANSFER: "Bank Transfer",
            PaymentMethod.CASH: "Cash",
            PaymentMethod.CHECK: "Check",
        }
        return labels.get(method, method.value)

    def _get_method_label_fr(self, method: PaymentMethod) -> str:
        labels = {
            PaymentMethod.MOBILE_MONEY: "Mobile Money",
            PaymentMethod.CARD: "Carte Bancaire",
            PaymentMethod.BANK_TRANSFER: "Virement Bancaire",
            PaymentMethod.CASH: "Espèces",
            PaymentMethod.CHECK: "Chèque",
        }
        return labels.get(method, method.value)


# Singleton instance
payment_processor_registry = PaymentProcessorRegistry()
