"""
Adapter: existing bank gateways (BANGE, Ecobank, MPGS) behind the connector
interface (phase F6). Their verified F1 behaviour is untouched — the adapter
only delegates and normalises. Refund is not implemented by any of them yet:
ProviderCapabilityMissing until the bank's refund API is specified.
"""

from __future__ import annotations

import json
from typing import Mapping, Optional

from app.modules.payments.services.gateway_reconciliation_service import normalize_gateway_status
from app.modules.payments.services.gateways.base import (
    GatewayPaymentRequest,
    GatewayPaymentResponse,
    GatewayServiceBase,
    xaf_integer_amount,
)

from .base import (
    NormalizedNotification,
    NormalizedStatus,
    NotificationRejected,
    PaymentConnector,
    ProviderCapabilityMissing,
    ProviderNotConfigured,
    RefundResult,
)
from .config_driven import MAX_NOTIFICATION_BYTES, _header


def _int_or_none(amount) -> Optional[int]:
    try:
        return xaf_integer_amount(amount) if amount is not None else None
    except ValueError:
        return None


class LegacyGatewayConnector(PaymentConnector):
    def __init__(self, code: str, gateway: GatewayServiceBase):
        self.code = code
        self.gateway = gateway

    async def initiate(self, request: GatewayPaymentRequest) -> GatewayPaymentResponse:
        return await self.gateway.create_payment(request)

    async def query_status(self, external_id: str) -> NormalizedStatus:
        res = await self.gateway.verify_payment(external_id)
        return NormalizedStatus(status=normalize_gateway_status(res.status), external_id=res.external_id,
                                amount=_int_or_none(res.amount), currency=res.currency, raw=res.raw_data)

    async def refund(self, external_id: str, amount: int, reason: str) -> RefundResult:
        raise ProviderCapabilityMissing(f"{self.code}: refund API not specified by the bank yet")

    def verify_notification(self, body: bytes, headers: Mapping[str, str],
                            remote_ip: Optional[str] = None) -> NormalizedNotification:
        if not self.gateway.is_webhook_configured():
            raise ProviderNotConfigured(f"{self.code}: webhook secret not configured")
        if len(body) > MAX_NOTIFICATION_BYTES:
            raise NotificationRejected("payload too large")
        signature = _header(headers, self.gateway.get_webhook_signature_header()) or ""
        if not signature or not self.gateway.verify_webhook_signature(body, signature):
            raise NotificationRejected("invalid signature")
        try:
            payload = json.loads(body.decode("utf-8"))
            data = self.gateway.parse_webhook_data(payload)
        except Exception as exc:  # malformed payload → refused, never applied
            raise NotificationRejected(f"unparseable payload: {type(exc).__name__}")
        return NormalizedNotification(
            provider=self.code, merchant_reference=data.merchant_reference,
            provider_reference=data.bank_reference, status=normalize_gateway_status(data.status),
            amount=_int_or_none(data.amount), currency=data.currency,
            occurred_at=data.transaction_date, raw=data.raw_data)
