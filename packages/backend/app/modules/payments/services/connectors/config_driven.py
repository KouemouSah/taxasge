"""
Config-driven connector (phase F6): executes a validated ProviderProfile.

Nothing here is specific to a provider. A provider with no request template
for an operation answers ProviderNotConfigured / ProviderCapabilityMissing —
never a guessed call. Outbound calls go only to the profile's https base URL
after the egress check (public host), without redirects.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import time
from datetime import datetime
from typing import Any, Dict, Mapping, Optional
from urllib.parse import quote

import httpx

from app.core.egress import validate_outbound_url
from app.modules.payments.services.gateways.base import (
    GatewayPaymentRequest,
    GatewayPaymentResponse,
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
from .profile import ProviderProfile, RequestTemplate, SignatureSpec

MAX_NOTIFICATION_BYTES = 64 * 1024


def read_secret(name: Optional[str]) -> Optional[str]:
    """Secret value by NAME: settings (Secret Manager mapped) then env."""
    if not name:
        return None
    from app.config import get_settings
    value = getattr(get_settings(), name, None) or os.environ.get(name)
    return str(value) if value else None


def get_path(data: Any, path: str) -> Any:
    cur = data
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def set_path(data: Dict[str, Any], path: str, value: Any) -> None:
    parts = path.split(".")
    cur = data
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value


def canonical_json(payload: Dict[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def compute_signature(spec: SignatureSpec, secret: str, body: bytes,
                      payload: Optional[Dict[str, Any]] = None,
                      timestamp: Optional[str] = None) -> str:
    if spec.over == "body":
        content = body
    else:
        content = "".join("" if get_path(payload or {}, f) is None else str(get_path(payload or {}, f))
                          for f in spec.over).encode("utf-8")
    if timestamp is not None and spec.timestamp_signed:
        content = timestamp.encode("utf-8") + b"." + content
    key = secret.encode("utf-8")
    if spec.algorithm == "hmac_sha256":
        digest = hmac.new(key, content, hashlib.sha256).digest()
    elif spec.algorithm == "hmac_sha512":
        digest = hmac.new(key, content, hashlib.sha512).digest()
    else:  # sha512_concat: SHA-512(content + secret)
        digest = hashlib.sha512(content + key).digest()
    encoded = digest.hex() if spec.encoding == "hex" else base64.b64encode(digest).decode("ascii")
    return spec.prefix + encoded


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    lowered = {k.lower(): v for k, v in headers.items()}
    return lowered.get(name.lower())


class ConfigDrivenConnector(PaymentConnector):
    def __init__(self, code: str, profile: ProviderProfile, environment: str):
        self.code = code
        self.profile = profile
        self.environment = environment

    # ------------------------------------------------------------ helpers
    def _require_enabled(self) -> None:
        if not self.profile.enabled_in(self.environment):
            raise ProviderNotConfigured(f"{self.code}: not enabled in {self.environment} "
                                        f"(spec_status={self.profile.spec_status})")

    def _secret(self, role: str) -> str:
        value = read_secret(self.profile.secrets.get(role))
        if not value:
            raise ProviderNotConfigured(f"{self.code}: secret '{role}' missing in Secret Manager")
        return value

    def normalize_status(self, raw: Any) -> str:
        return self.profile.status_mapping.get(str(raw or "").strip().lower(), "unknown")

    # ------------------------------------------------------- notifications
    def verify_notification(self, body: bytes, headers: Mapping[str, str],
                            remote_ip: Optional[str] = None) -> NormalizedNotification:
        self._require_enabled()
        spec, mapping = self.profile.inbound_signature, self.profile.notification
        if spec is None or mapping is None:
            raise ProviderNotConfigured(f"{self.code}: inbound signature / mapping not configured")
        if len(body) > MAX_NOTIFICATION_BYTES:
            raise NotificationRejected("payload too large")
        if self.profile.allowed_callback_ips:
            try:
                ip = ipaddress.ip_address(remote_ip or "")
            except ValueError:
                raise NotificationRejected("source address unknown")
            if not any(ip in ipaddress.ip_network(n, strict=False) for n in self.profile.allowed_callback_ips):
                raise NotificationRejected("source address not allowed")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise NotificationRejected("payload is not JSON")
        if not isinstance(payload, dict):
            raise NotificationRejected("payload is not an object")

        timestamp = None
        if spec.timestamp_header:
            timestamp = _header(headers, spec.timestamp_header)
            try:
                ts = int(timestamp or "")
            except ValueError:
                raise NotificationRejected("timestamp missing")
            if abs(time.time() - ts) > spec.replay_window_seconds:
                raise NotificationRejected("timestamp outside the replay window")
        received = _header(headers, spec.header) or ""
        expected = compute_signature(spec, self._secret("webhook"), body, payload, timestamp)
        if not received or not hmac.compare_digest(received.encode(), expected.encode()):
            raise NotificationRejected("invalid signature")

        provider_ref = get_path(payload, mapping.provider_reference)
        if not provider_ref:
            raise NotificationRejected("provider reference missing")
        amount_raw = get_path(payload, mapping.amount)
        try:
            amount = xaf_integer_amount(amount_raw) if amount_raw is not None else None
        except ValueError:
            amount = None  # F1 sends a non-integer amount to review
        occurred = None
        if mapping.occurred_at:
            raw_dt = get_path(payload, mapping.occurred_at)
            try:
                occurred = datetime.fromisoformat(str(raw_dt).replace("Z", "+00:00")) if raw_dt else None
            except ValueError:
                occurred = None
        return NormalizedNotification(
            provider=self.code,
            merchant_reference=get_path(payload, mapping.merchant_reference),
            provider_reference=str(provider_ref),
            status=self.normalize_status(get_path(payload, mapping.status)),
            amount=amount,
            currency=(get_path(payload, mapping.currency) if mapping.currency else None) or self.profile.currency,
            occurred_at=occurred,
            raw=payload,
        )

    # ------------------------------------------------------------ outbound
    def _template(self, op: str) -> RequestTemplate:
        self._require_enabled()
        if not getattr(self.profile.capabilities, op):
            raise ProviderCapabilityMissing(f"{self.code}: '{op}' not offered by the provider")
        tpl = getattr(self.profile.requests, op)
        if tpl is None:
            raise ProviderNotConfigured(f"{self.code}: no request template for '{op}'")
        return tpl

    async def _auth_headers(self, client: httpx.AsyncClient, base_url: str) -> Dict[str, str]:
        auth = self.profile.auth
        if auth.method == "none":
            return {}
        if auth.method == "api_key":
            return {auth.header_name: self._secret("api_key")}
        if auth.method == "bearer_token":
            return {"Authorization": f"Bearer {self._secret('token')}"}
        if auth.method == "basic":
            raw = f"{self._secret('username')}:{self._secret('password')}".encode()
            return {"Authorization": "Basic " + base64.b64encode(raw).decode()}
        if auth.method == "oauth2_client_credentials":
            resp = await client.post(base_url + auth.token_path, data={
                "grant_type": "client_credentials",
                "client_id": self._secret("client_id"),
                "client_secret": self._secret("client_secret"),
            })
            resp.raise_for_status()
            token = resp.json().get("access_token")
            if not token:
                raise ProviderNotConfigured(f"{self.code}: token endpoint returned no access_token")
            return {"Authorization": f"Bearer {token}"}
        # mtls: a client certificate must be provisioned with the agreement.
        raise ProviderNotConfigured(f"{self.code}: mTLS client certificate not provisioned")

    def _build_body(self, tpl: RequestTemplate, values: Dict[str, Any]) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        for provider_field, src in tpl.body.items():
            value = src[len("const:"):] if src.startswith("const:") else values.get(src)
            if value is not None:
                set_path(body, provider_field, value)
        return body

    async def _call(self, op: str, values: Dict[str, Any]) -> Dict[str, Any]:
        tpl = self._template(op)
        base_url = self.profile.base_url_for(self.environment)
        if not base_url:
            raise ProviderNotConfigured(f"{self.code}: no base URL for {self.environment}")
        validate_outbound_url(base_url)
        t = self.profile.timeouts
        timeout = httpx.Timeout(t.read_seconds, connect=t.connect_seconds)
        path = tpl.path.format(**{k: quote(str(v), safe="") for k, v in values.items() if v is not None})
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            headers = {"Content-Type": "application/json", **await self._auth_headers(client, base_url)}
            body = self._build_body(tpl, values)
            raw = canonical_json(body) if tpl.method == "POST" else b""
            if self.profile.outbound_signature:
                spec = self.profile.outbound_signature
                headers[spec.header] = compute_signature(spec, self._secret("signing"), raw, body)
            last_exc: Optional[Exception] = None
            for _ in range(t.retries + 1):
                try:
                    resp = await client.request(tpl.method, base_url + path,
                                                content=raw if raw else None, headers=headers)
                    resp.raise_for_status()
                    data = resp.json()
                    return {k: get_path(data, p) for k, p in tpl.response.items()} | {"_raw": data}
                except (httpx.TransportError, httpx.HTTPStatusError, ValueError) as exc:
                    last_exc = exc
            raise ConnectionError(f"{self.code}: {op} failed: {type(last_exc).__name__}")

    async def initiate(self, request: GatewayPaymentRequest) -> GatewayPaymentResponse:
        values = {
            "amount": xaf_integer_amount(request.amount), "currency": request.currency,
            "reference": request.reference, "description": request.description,
            "callback_url": request.callback_url, "return_url": request.return_url,
            "customer_phone": request.customer_phone, "customer_email": request.customer_email,
        }
        if request.currency != self.profile.currency:
            raise ValueError("currency not supported by this provider")
        out = await self._call("initiate", values)
        return GatewayPaymentResponse(
            success=bool(out.get("external_id")), external_id=str(out.get("external_id") or ""),
            redirect_url=out.get("redirect_url"), status=self.normalize_status(out.get("status")),
            error=None if out.get("external_id") else "no external id returned")

    async def query_status(self, external_id: str) -> NormalizedStatus:
        out = await self._call("status", {"external_id": external_id})
        amount = out.get("amount")
        try:
            amount = xaf_integer_amount(amount) if amount is not None else None
        except ValueError:
            amount = None
        return NormalizedStatus(status=self.normalize_status(out.get("status")), external_id=external_id,
                                amount=amount, currency=out.get("currency"), raw=out.get("_raw") or {})

    async def refund(self, external_id: str, amount: int, reason: str) -> RefundResult:
        out = await self._call("refund", {"external_id": external_id, "amount": int(amount),
                                          "description": reason})
        return RefundResult(accepted=out.get("status") is not None,
                            external_id=str(out.get("external_id") or external_id),
                            status=self.normalize_status(out.get("status")))
