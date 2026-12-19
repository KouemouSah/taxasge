"""
Payment provider registry service (phase F6).

- Loads and validates profiles (payment_providers) with ProviderProfile.
- Status for the treasury screen: enabled here, secrets present (names
  only, never values), gateway registered, citizen-visible.
- Citizen-facing methods = manual methods + electronic methods whose
  provider is enabled for THIS environment and fully configured.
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
MANUAL_METHODS = ("cash", "check")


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


def processor_provider_code(processor) -> Optional[str]:
    """Provider code that serves an electronic processor (None = manual)."""
    if getattr(getattr(processor, "processor_type", None), "value", None) == "manual":
        return None
    gateway = getattr(processor, "gateway", None)
    if gateway is not None:
        key = gateway.get_webhook_routing_code()
        return next((c for c, k in GATEWAY_KEYS.items() if k == key), key)
    return "BANGE"  # legacy BangeProcessor (not wrapped in GatewayProcessor)


async def citizen_methods_info(conn, registry=None) -> List[Dict[str, Any]]:
    """Registry methods filtered: an electronic method is shown only when its
    provider is ready in this environment."""
    registry = registry or _registry()
    profiles = await load_profiles(conn)
    visible = []
    for info in registry.get_methods_info():
        if info["code"] in MANUAL_METHODS:
            visible.append(info)
            continue
        try:
            from app.modules.payments.models.payment import PaymentMethod
            processor = registry.get_processor(PaymentMethod(info["code"]))
        except Exception:
            processor = None
        code = processor_provider_code(processor) if processor else None
        if code and provider_ready(code, (profiles.get(code) or {}).get("profile"), registry):
            visible.append(info)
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
