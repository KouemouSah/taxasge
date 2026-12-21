"""
Payment provider registry service (phase F6).

- Loads and validates profiles (payment_providers) with ProviderProfile.
- Status for the treasury screen: enabled here, secrets present (names
  only, never values), gateway registered, citizen-visible.
- Citizen-facing methods = manual methods + electronic methods with a
  ready provider route (payment_method_routes, F6b).
- Connector factory: legacy gateways, config-driven providers, simulator.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from loguru import logger
from pydantic import ValidationError

from .base import PaymentConnector, ProviderNotConfigured
from .config_driven import ConfigDrivenConnector, read_secret
from .profile import ProviderProfile

# payment_providers.code -> gateway registry key (webhook routing code)
GATEWAY_KEYS = {"BANGE": "BANGE", "ECOBANK": "ECOBANK", "ECOBANK_MPGS": "ECOBANK_MPGS",
                "SIMULATOR": "SIMULATOR"}


def _environment() -> str:
    from app.config import get_settings
    return get_settings().ENVIRONMENT


def parse_profile(raw: Any) -> ProviderProfile:
    data = json.loads(raw) if isinstance(raw, str) else raw
    return ProviderProfile.model_validate(data or {})


async def load_profiles(conn) -> Dict[str, Dict[str, Any]]:
    """{code: {name, profile|None, error|None}} — an invalid profile is
    reported, never used."""
    out: Dict[str, Dict[str, Any]] = {}
    for r in await conn.fetch("SELECT code, name, profile, updated_at FROM payment_providers ORDER BY code"):
        entry = {"name": r["name"], "profile": None, "error": None, "updated_at": r["updated_at"]}
        try:
            entry["profile"] = parse_profile(r["profile"])
        except (ValidationError, ValueError) as exc:
            entry["error"] = str(exc).splitlines()[0][:300]
            logger.error(f"payment_providers.{r['code']}: invalid profile ({entry['error']})")
        out[r["code"]] = entry
    return out


def secrets_status(profile: ProviderProfile) -> Dict[str, bool]:
    return {role: bool(read_secret(name)) for role, name in profile.secrets.items()}


def provider_ready(code: str, profile: Optional[ProviderProfile], registry=None) -> bool:
    """Enabled here, every declared secret present, and (legacy/simulator)
    the gateway registered with its webhook secret."""
    if profile is None or not profile.enabled_in(_environment()):
        return False
    if not all(secrets_status(profile).values()):
        return False
    if profile.integration in ("legacy_gateway", "simulator"):
        registry = registry or _registry()
        proc = registry.get_gateway_by_bank_code(GATEWAY_KEYS.get(code, code))
        gateway = getattr(proc, "gateway", None)
        if proc is None:
            return False
        if gateway is not None and not gateway.is_webhook_configured():
            return False
        if gateway is None and not read_secret(profile.secrets.get("webhook")):
            return False
    return True


def _registry():
    from app.modules.payments.services.processors import payment_processor_registry
    return payment_processor_registry


ELECTRONIC_METHODS = ("mobile_money", "card", "bank_transfer")


async def citizen_methods_info(conn, registry=None) -> List[Dict[str, Any]]:
    """Methods a citizen may use here: manual methods + every electronic
    method with at least one READY provider route (F6b), each with its
    providers so the client can let the payer pick a wallet."""
    from app.modules.payments.models.payment import PaymentMethod
    from .routing import ready_routes
    registry = registry or _registry()
    visible = registry.get_methods_info()  # manual methods
    for method in ELECTRONIC_METHODS:
        routes = await ready_routes(conn, method, registry)
        if routes:
            visible.append(registry.method_info(PaymentMethod(method), [r.public() for r in routes]))
    return visible


async def providers_status(conn, registry=None) -> List[Dict[str, Any]]:
    registry = registry or _registry()
    env = _environment()
    out = []
    for code, entry in (await load_profiles(conn)).items():
        p: Optional[ProviderProfile] = entry["profile"]
        proc = registry.get_gateway_by_bank_code(GATEWAY_KEYS.get(code, code))
        gateway = getattr(proc, "gateway", None)
        out.append({
            "code": code,
            "name": entry["name"],
            "profile_valid": p is not None,
            "profile_error": entry["error"],
            "integration": p.integration if p else None,
            "spec_status": p.spec_status if p else None,
            "spec_note": p.spec_note if p else None,
            "environment": env,
            "enabled_environments": list(p.enabled_environments) if p else [],
            "enabled_here": bool(p and p.enabled_in(env)),
            "secrets": secrets_status(p) if p else {},
            "gateway_registered": proc is not None,
            "webhook_configured": bool(gateway and gateway.is_webhook_configured()),
            "capabilities": p.capabilities.model_dump() if p else {},
            "ready": provider_ready(code, p, registry),
            "updated_at": entry["updated_at"].isoformat() if entry["updated_at"] else None,
        })
    return out


def build_connector(code: str, profile: ProviderProfile, registry=None) -> PaymentConnector:
    env = _environment()
    if not profile.enabled_in(env):
        raise ProviderNotConfigured(f"{code}: not enabled in {env} (spec_status={profile.spec_status})")
    if profile.integration == "config_driven":
        return ConfigDrivenConnector(code, profile, env)
    registry = registry or _registry()
    proc = registry.get_gateway_by_bank_code(GATEWAY_KEYS.get(code, code))
    gateway = getattr(proc, "gateway", None)
    if gateway is None:
        raise ProviderNotConfigured(f"{code}: gateway not registered (credentials missing)")
    if profile.integration == "simulator":
        from .simulator import SimulatorConnector
        return SimulatorConnector(gateway)
    from .legacy import LegacyGatewayConnector
    return LegacyGatewayConnector(code, gateway)
