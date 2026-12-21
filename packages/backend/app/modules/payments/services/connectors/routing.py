"""
Payment method → provider routing (phase F6b).

payment_method_routes decides which providers serve an electronic method,
by priority. Only READY providers count (profile enabled in this
environment, every declared secret present, gateway registered for legacy
integrations): a method with no ready provider is neither shown to the
citizen nor accepted at initiation. Nothing is served "by default" by a
bank any more.

Mobile money is per wallet: a phone number belongs to ONE operator, so
when several wallets are ready the payer chooses (provider_code) and an
initiation never falls back from one wallet to another. Redirect flows
(bank checkout) may fall back to the next ready provider.

Config-driven providers are executed through ConnectorGateway, an adapter
that lets the generic GatewayProcessor (service_payments record, events,
F1 reconciliation) drive a ConfigDrivenConnector unchanged.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from loguru import logger

from app.modules.payments.services.gateways.base import (
    GatewayPaymentRequest,
    GatewayPaymentResponse,
    GatewayServiceBase,
    GatewayStatusResponse,
    GatewayWebhookData,
)

from .base import ConnectorError, ProviderNotConfigured
from .config_driven import ConfigDrivenConnector
from .profile import ProviderProfile

_CACHE_TTL_SECONDS = 30
_cache: Dict[str, Any] = {"expires": 0.0, "routes": None}


# Messages for the payer (Spanish: payment messages are Spanish, i18n debt
# tracked with the communications backlog); clients translate by code.
ROUTING_MESSAGES_ES = {
    "METHOD_NOT_AVAILABLE": "Este método de pago no está disponible en este momento.",
    "PROVIDER_REQUIRED": "Elija el monedero móvil con el que desea pagar.",
    "PROVIDER_NOT_AVAILABLE": "El monedero elegido no está disponible en este momento.",
    "PHONE_INVALID": "Número de teléfono no válido (+240 y 9 dígitos).",
}


class RoutingError(Exception):
    """Machine-readable code in str(e): METHOD_NOT_AVAILABLE,
    PROVIDER_REQUIRED, PROVIDER_NOT_AVAILABLE."""


@dataclass(frozen=True)
class ProviderRoute:
    code: str
    name: str
    priority: int
    profile: ProviderProfile

    @property
    def flow(self) -> str:
        return self.profile.flow

    def public(self) -> Dict[str, Any]:
        """What a citizen client needs (no configuration internals)."""
        return {"code": self.code, "name": self.name, "flow": self.flow,
                "push_timeout_seconds": self.profile.push_timeout_seconds
                if self.flow == "push_request" else None}


def _as_dict(value) -> Dict[str, Any]:
    import json
    return json.loads(value) if isinstance(value, (str, bytes)) else dict(value or {})


def invalidate_routes_cache() -> None:
    _cache["expires"] = 0.0
    _cache["routes"] = None


async def _all_routes(conn) -> List[Dict[str, Any]]:
    now = time.monotonic()
    if _cache["routes"] is not None and _cache["expires"] > now:
        return _cache["routes"]
    rows = await conn.fetch("""
        SELECT r.payment_method::text AS payment_method, r.provider_code, r.priority,
               r.is_active, p.name, p.profile
        FROM payment_method_routes r
        JOIN payment_providers p ON p.code = r.provider_code
        ORDER BY r.payment_method, r.priority, r.provider_code
    """)
    routes = [dict(r) for r in rows]
    _cache["routes"], _cache["expires"] = routes, now + _CACHE_TTL_SECONDS
    return routes


async def list_routes(conn) -> List[Dict[str, Any]]:
    """Every route with its readiness — the treasury screen."""
    from .provider_service import parse_profile, provider_ready
    out = []
    for r in await _all_routes(conn):
        try:
            profile = parse_profile(r["profile"])
        except Exception:
            profile = None
        out.append({
            "payment_method": r["payment_method"], "provider_code": r["provider_code"],
            "provider_name": r["name"], "priority": r["priority"], "is_active": r["is_active"],
            "flow": profile.flow if profile else None,
            "ready": bool(r["is_active"] and profile and provider_ready(r["provider_code"], profile)),
        })
    return out


async def ready_routes(conn, method: str, registry=None) -> List[ProviderRoute]:
    """Active routes of `method` whose provider is ready here, by priority."""
    from .provider_service import parse_profile, provider_ready
    out: List[ProviderRoute] = []
    for r in await _all_routes(conn):
        if r["payment_method"] != method or not r["is_active"]:
            continue
        try:
            profile = parse_profile(r["profile"])
        except Exception as exc:  # an invalid profile is reported, never used
            logger.error(f"payment route {method}->{r['provider_code']}: invalid profile ({type(exc).__name__})")
            continue
        if provider_ready(r["provider_code"], profile, registry):
            out.append(ProviderRoute(r["provider_code"], r["name"], r["priority"], profile))
    return out


async def resolve_routes(conn, method: str, provider_code: Optional[str],
                         registry=None) -> List[ProviderRoute]:
    """Routes to try, in order, for an initiation.

    - provider_code given: exactly that provider, if it is a ready route;
    - otherwise one wallet only for wallet flows (the payer must choose
      when several are ready); redirect flows keep every ready provider
      as fallbacks.
    """
    routes = await ready_routes(conn, method, registry)
    if not routes:
        raise RoutingError("METHOD_NOT_AVAILABLE")
    if provider_code:
        chosen = [r for r in routes if r.code == provider_code.upper()]
        if not chosen:
            raise RoutingError("PROVIDER_NOT_AVAILABLE")
        return chosen
    wallets = [r for r in routes if r.flow != "redirect"]
    if wallets:
        if len(routes) > 1:
            raise RoutingError("PROVIDER_REQUIRED")
        return routes
    return routes


# ------------------------------------------------------------------ adapter
class ConnectorGateway(GatewayServiceBase):
    """A ConfigDrivenConnector seen as a gateway by GatewayProcessor.

    Notifications do not come through here: the webhook route calls
    connector.verify_notification (headers, source IP, replay window)."""

    def __init__(self, connector: ConfigDrivenConnector, name: str):
        self.connector = connector
        self.bank_code = connector.code
        self.bank_name = name

    async def create_payment(self, request: GatewayPaymentRequest) -> GatewayPaymentResponse:
        try:
            return await self.connector.initiate(request)
        except (ConnectorError, ConnectionError, ValueError) as exc:
            return GatewayPaymentResponse(success=False, error=f"{type(exc).__name__}: {exc}"[:300])

    async def verify_payment(self, external_reference: str) -> GatewayStatusResponse:
        try:
            st = await self.connector.query_status(external_reference)
        except (ConnectorError, ConnectionError, ValueError) as exc:
            return GatewayStatusResponse(external_id=external_reference, status="unknown",
                                         error=f"{type(exc).__name__}")
        return GatewayStatusResponse(external_id=st.external_id or external_reference, status=st.status,
                                     paid=st.status == "succeeded", amount=st.amount,
                                     currency=st.currency or "XAF", raw_data=st.raw)

    def verify_webhook_signature(self, payload: bytes, signature: str) -> bool:
        return False  # never used: see class docstring (fail closed)

    def parse_webhook_data(self, payload: Dict[str, Any]) -> GatewayWebhookData:
        raise ProviderNotConfigured("config-driven notifications go through verify_notification")

    def get_supported_methods(self) -> List[str]:
        return []  # routing decides, not the gateway

    def get_webhook_routing_code(self) -> str:
        return self.connector.code

    def is_webhook_configured(self) -> bool:
        from .config_driven import read_secret
        return bool(read_secret(self.connector.profile.secrets.get("webhook")))


def build_route_processor(route: ProviderRoute, registry) -> Tuple[Any, str]:
    """(processor, provider_code) for a ready route."""
    from .provider_service import GATEWAY_KEYS, _environment
    if route.profile.integration == "config_driven":
        from app.modules.payments.services.processors.gateway_processor import GatewayProcessor
        connector = ConfigDrivenConnector(route.code, route.profile, _environment())
        return GatewayProcessor(ConnectorGateway(connector, route.name)), route.code
    proc = registry.get_gateway_by_bank_code(GATEWAY_KEYS.get(route.code, route.code))
    if proc is None:
        raise ProviderNotConfigured(f"{route.code}: gateway not registered")
    return proc, route.code


async def payment_instructions(conn, payment: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Payer instructions of an open wallet payment, rebuilt from the server
    side only: the payment row (reference, flow) and the profile of the
    provider that opened it (merchant / USSD code). The waiting screens
    render these and never values carried in a URL — a crafted link must not
    be able to show an attacker's merchant code on our domain."""
    flow = payment.get("gateway_flow")
    if flow not in ("push_request", "payer_initiated"):
        return None
    out: Dict[str, Any] = {"flow": flow, "payment_reference": payment.get("payment_reference"),
                           "payer_phone_masked": None, "merchant_code": None, "ussd_code": None}
    if flow == "payer_initiated" and payment.get("gateway_provider"):
        row = await conn.fetchrow("SELECT profile FROM payment_providers WHERE code = $1",
                                  payment["gateway_provider"])
        try:
            profile = ProviderProfile.model_validate(_as_dict(row["profile"])) if row else None
        except Exception as e:  # invalid profile: show nothing rather than guess
            logger.error(f"payment instructions {payment['gateway_provider']}: {type(e).__name__}")
            profile = None
        instr = profile.payer_instructions if profile else None
        if instr is None:
            return None
        out["merchant_code"], out["ussd_code"] = instr.merchant_code, instr.ussd_code
    return out


async def processor_for_payment(conn, provider_code: Optional[str], registry):
    """Processor of the provider that OPENED a payment (status, cancel,
    sweep). None when the provider is no longer usable here."""
    if not provider_code:
        return None
    from .provider_service import GATEWAY_KEYS, _environment, parse_profile
    row = await conn.fetchrow("SELECT name, profile FROM payment_providers WHERE code = $1", provider_code)
    if row is None:
        return None
    try:
        profile = parse_profile(row["profile"])
    except Exception:
        return None
    if profile.integration == "config_driven":
        if not profile.enabled_in(_environment()):
            return None
        from app.modules.payments.services.processors.gateway_processor import GatewayProcessor
        return GatewayProcessor(ConnectorGateway(
            ConfigDrivenConnector(provider_code, profile, _environment()), row["name"]))
    return registry.get_gateway_by_bank_code(GATEWAY_KEYS.get(provider_code, provider_code))
