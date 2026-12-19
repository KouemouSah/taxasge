"""
Payment connector interface (phase F6).

Every provider — existing bank gateways, config-driven providers filled in
after an agreement, the simulator — answers the same four operations. The
reconciliation (F1) only ever sees normalised data.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Mapping, Optional

from app.modules.payments.services.gateways.base import (  # noqa: F401 (re-export)
    GatewayPaymentRequest,
    GatewayPaymentResponse,
)


class ConnectorError(Exception):
    """Base error of the connector layer."""


class ProviderNotConfigured(ConnectorError):
    """Profile not enabled here, specification or secrets missing."""


class ProviderCapabilityMissing(ConnectorError):
    """The provider does not offer this operation (per its profile)."""


class NotificationRejected(ConnectorError):
    """Signature, timestamp, source IP or payload refused (fail closed)."""


@dataclass
class NormalizedStatus:
    status: str                       # succeeded | failed | cancelled | pending | refunded | unknown
    external_id: str = ""
    amount: Optional[int] = None      # XAF integer
    currency: Optional[str] = None
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class NormalizedNotification:
    provider: str
    merchant_reference: Optional[str]
    provider_reference: str
    status: str
    amount: Optional[int]
    currency: Optional[str]
    occurred_at: Optional[datetime] = None
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class RefundResult:
    accepted: bool
    external_id: str = ""
    status: str = "pending"
    error: Optional[str] = None


class PaymentConnector(ABC):
    code: str = ""

    @abstractmethod
    async def initiate(self, request: GatewayPaymentRequest) -> GatewayPaymentResponse: ...

    @abstractmethod
    async def query_status(self, external_id: str) -> NormalizedStatus: ...

    @abstractmethod
    async def refund(self, external_id: str, amount: int, reason: str) -> RefundResult: ...

    @abstractmethod
    def verify_notification(self, body: bytes, headers: Mapping[str, str],
                            remote_ip: Optional[str] = None) -> NormalizedNotification: ...
