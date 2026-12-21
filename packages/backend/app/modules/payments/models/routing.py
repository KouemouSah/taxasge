"""
Citizen-facing payment routing models (phase F6b).

Shared by every payment entry point (service request, wizard, licence,
bundle, batch) so the clients get one contract: which wallets/providers
serve a method, and what the payer must do after initiation.
"""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel

Flow = Literal["redirect", "push_request", "payer_initiated"]
PROVIDER_CODE_PATTERN = r"^[A-Z][A-Z0-9_]{1,29}$"


class PaymentProviderOption(BaseModel):
    """A ready provider serving a method (the payer may have to choose)."""
    code: str
    name: str
    flow: Flow
    push_timeout_seconds: Optional[int] = None


class PaymentInstructions(BaseModel):
    """What the payer does next when there is no checkout page.

    push_request: approve the request on the phone before `expires_at`.
    payer_initiated: pay from the wallet with merchant_code + reference.
    """
    flow: Flow
    payment_reference: Optional[str] = None
    payer_phone_masked: Optional[str] = None
    merchant_code: Optional[str] = None
    ussd_code: Optional[str] = None


def providers_of(method_info: Dict[str, Any]) -> List[PaymentProviderOption]:
    return [PaymentProviderOption(**p) for p in method_info.get("providers") or []]


def instructions_from(result: Any) -> Optional[PaymentInstructions]:
    """PaymentInitResult → instructions (None for redirect / manual)."""
    meta = getattr(result, "metadata", None) or {}
    flow = meta.get("flow")
    if flow not in ("push_request", "payer_initiated"):
        return None
    return PaymentInstructions(
        flow=flow,
        payment_reference=meta.get("payment_reference"),
        payer_phone_masked=meta.get("payer_phone_masked"),
        merchant_code=meta.get("merchant_code"),
        ussd_code=meta.get("ussd_code"),
    )

