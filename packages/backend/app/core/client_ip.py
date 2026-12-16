"""Single source of truth for the client IP behind Cloud Run.

Measured on staging 2026-12-16:
- ``request.client.host`` is Cloud Run's front-end proxy (169.254.169.126) for
  EVERY request, so IP rate limits keyed on it were one global bucket
  (10 failed logins by anyone locked every login for 15 minutes);
- the FIRST ``X-Forwarded-For`` entry is whatever the caller sent
  (a forged ``203.0.113.77`` was recorded as the client).

The Google front end APPENDS the address it received the connection from, so
the trustworthy value is the N-th entry from the RIGHT, N being the number of
Google proxies in front of the service (``CLIENT_IP_TRUSTED_HOPS``):
1 for a direct ``*.run.app`` URL, 2 behind an external HTTPS load balancer
(which appends ``<client>, <lb-ip>``).
"""
from __future__ import annotations

import ipaddress
from typing import Any, Iterable, Optional, Tuple

from starlette.requests import Request


def _normalise(value: str) -> Optional[str]:
    try:
        return str(ipaddress.ip_address(value.strip()))
    except ValueError:
        return None


def resolve_client_ip(xff: Optional[str], peer: Optional[str], trusted_hops: int) -> Optional[str]:
    """Pure function (unit-tested): pick the client IP.

    ``xff`` raw X-Forwarded-For header, ``peer`` socket peer address,
    ``trusted_hops`` number of trusted proxies appending to XFF (>= 1).
    Entries LEFT of the trusted window are caller-controlled and ignored.
    """
    hops = max(1, trusted_hops)
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if len(parts) >= hops:
            ip = _normalise(parts[-hops])
            if ip:
                return ip
        # Fewer entries than trusted proxies (local dev, misconfiguration):
        # fall back to the socket peer rather than to a forgeable value.
    return _normalise(peer) if peer else None


def _trusted_hops() -> int:
    from app.config import get_settings

    return int(getattr(get_settings(), "CLIENT_IP_TRUSTED_HOPS", 1) or 1)


def get_client_ip(request: Optional[Request]) -> Optional[str]:
    """Client IP for a FastAPI/Starlette request (None when unknown)."""
    if request is None:
        return None
    peer = request.client.host if request.client else None
    return resolve_client_ip(request.headers.get("x-forwarded-for"), peer, _trusted_hops())


def client_ip_from_scope(scope: Any) -> Optional[str]:
    """Same as get_client_ip() for raw ASGI middleware scopes."""
    headers: Iterable[Tuple[bytes, bytes]] = scope.get("headers") or []
    xff = None
    for name, value in headers:
        if name.lower() == b"x-forwarded-for":
            xff = value.decode("latin-1")
            break
    client = scope.get("client")
    peer = str(client[0]) if client and len(client) >= 1 else None
    return resolve_client_ip(xff, peer, _trusted_hops())
