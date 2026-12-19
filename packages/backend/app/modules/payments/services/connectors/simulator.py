"""
Signed payment simulator (phase F6) — development / testing / staging only.

Plays a provider end to end through the REAL paths: gateway registry,
POST /webhooks/SIMULATOR (signature checked, fail closed), F1
reconciliation. It is how the contract suite and staging demos exercise a
provider without a bank. Refused in production at construction.

Signature: HMAC-SHA256 (hex) of the raw body with PAYMENT_SIMULATOR_SECRET,
header X-Simulator-Signature. Outcomes live in process memory: an unknown
reference reads 'pending' (never a false success).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional

from app.modules.payments.services.gateways.base import (
    GatewayPaymentRequest,
    GatewayPaymentResponse,
    GatewayServiceBase,
    GatewayStatusResponse,
    GatewayWebhookData,
    xaf_integer_amount,
)

from .base import ProviderNotConfigured, RefundResult
from .legacy import LegacyGatewayConnector

SIMULATOR_CODE = "SIMULATOR"
SIGNATURE_HEADER = "X-Simulator-Signature"


def _environment() -> str:
    from app.config import get_settings
    return get_settings().ENVIRONMENT


class SimulatorGateway(GatewayServiceBase):
    bank_code = SIMULATOR_CODE
    bank_name = "Simulador de pagos (no producción)"

    def __init__(self, secret: Optional[str] = None):
        if _environment() == "production":
            raise ProviderNotConfigured("the payment simulator is refused in production")
        if secret is None:
            from app.config import get_settings
            secret = get_settings().PAYMENT_SIMULATOR_SECRET
        self.webhook_secret = secret
        self._payments: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------ gateway
    async def create_payment(self, request: GatewayPaymentRequest) -> GatewayPaymentResponse:
        if request.currency != "XAF":
            return GatewayPaymentResponse(success=False, error="currency not supported")
        amount = xaf_integer_amount(request.amount)
        external_id = f"SIM-{uuid.uuid4().hex[:16].upper()}"
        self._payments[external_id] = {"reference": request.reference, "amount": amount,
                                       "currency": "XAF", "status": "pending"}
        sep = "&" if "?" in (request.return_url or "") else "?"
        return GatewayPaymentResponse(success=True, external_id=external_id,
                                      redirect_url=f"{request.return_url}{sep}simulated={external_id}",
                                      status="pending")

    async def verify_payment(self, external_reference: str) -> GatewayStatusResponse:
        p = self._payments.get(external_reference)
        if not p:
            return GatewayStatusResponse(external_id=external_reference, status="pending")
        return GatewayStatusResponse(external_id=external_reference, status=p["status"],
                                     paid=p["status"] == "succeeded", amount=Decimal(p["amount"]),
                                     currency=p["currency"], raw_data=dict(p))

    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        if not self.webhook_secret:
            return False
        return hmac.compare_digest(self.sign(payload), (signature or "").strip())

    def parse_webhook_data(self, payload: Dict[str, Any]) -> GatewayWebhookData:
        occurred = payload.get("occurred_at")
        return GatewayWebhookData(
            bank_code=SIMULATOR_CODE,
            bank_reference=str(payload["provider_reference"]),
            merchant_reference=str(payload.get("merchant_reference") or ""),
            status=str(payload.get("status") or ""),
            amount=Decimal(str(payload["amount"])) if payload.get("amount") is not None else None,
            currency=str(payload.get("currency") or "XAF"),
            transaction_date=datetime.fromisoformat(occurred) if occurred else None,
            raw_data=payload,
        )

    def get_supported_methods(self) -> List[str]:
        return ["card", "mobile_money", "bank_transfer"]

    def get_webhook_signature_header(self) -> str:
        return SIGNATURE_HEADER

    # ------------------------------------------------------- test helpers
    def sign(self, body: bytes) -> str:
        if not self.webhook_secret:
            raise ProviderNotConfigured("PAYMENT_SIMULATOR_SECRET not configured")
        return hmac.new(self.webhook_secret.encode(), body, hashlib.sha256).hexdigest()

    def settle(self, external_id: str, status: str, amount: Optional[int] = None) -> bytes:
        """Set the outcome and return the notification body the provider would send."""
        p = self._payments[external_id]
        p["status"] = status
        body = {
            "merchant_reference": p["reference"], "provider_reference": external_id,
            "status": status, "amount": p["amount"] if amount is None else amount,
            "currency": p["currency"], "occurred_at": datetime.now(timezone.utc).isoformat(),
        }
        return json.dumps(body, sort_keys=True).encode()


class SimulatorConnector(LegacyGatewayConnector):
    """Simulator through the connector interface; it also simulates refunds."""

    def __init__(self, gateway: Optional[SimulatorGateway] = None):
        super().__init__(SIMULATOR_CODE, gateway or SimulatorGateway())

    async def refund(self, external_id: str, amount: int, reason: str) -> RefundResult:
        p = self.gateway._payments.get(external_id)
        if not p or p["status"] != "succeeded":
            return RefundResult(accepted=False, external_id=external_id, status="failed",
                                error="only a succeeded payment can be refunded")
        if int(amount) <= 0 or int(amount) > p["amount"]:
            return RefundResult(accepted=False, external_id=external_id, status="failed",
                                error="refund amount out of range")
        p["status"] = "refunded"
        return RefundResult(accepted=True, external_id=external_id, status="refunded")
