"""
Outbound request guard (SSRF protection).

Every server-side request whose destination can be influenced by an API caller
or by data an API caller can write (webhook endpoints, provider URLs, ...) MUST
go through :func:`validate_outbound_url` and :func:`validate_outbound_headers`.

Why: on Cloud Run the metadata server (169.254.169.254 / metadata.google.internal)
hands out OAuth tokens of the runtime service account to anyone inside the
container who sends ``Metadata-Flavor: Google``. Incident 2026-12-14: a webhook
"test" fetched that endpoint and returned the token to the attacker.

Two layers:
- ``check_url_syntax``: static checks, no network — used in Pydantic validators.
- ``validate_outbound_url``: static checks + DNS resolution, every resolved
  address must be globally routable — used right before sending the request.

Callers must also send with redirects disabled (httpx default
``follow_redirects=False``), otherwise a public host could 302 to an internal one.
"""

from __future__ import annotations

import ipaddress
import socket
from typing import Iterable, Mapping, Optional
from urllib.parse import urlsplit

__all__ = [
    "UnsafeOutboundRequestError",
    "ALLOWED_SCHEMES",
    "ALLOWED_PORTS",
    "check_url_syntax",
    "validate_outbound_url",
    "validate_outbound_headers",
    "is_public_ip",
]


class UnsafeOutboundRequestError(ValueError):
    """Raised when an outbound URL or header set is not allowed."""


ALLOWED_SCHEMES = frozenset({"https"})
# None = scheme default (443). Partners (WhatsApp, banks, SMS) all use 443.
ALLOWED_PORTS = frozenset({None, 443})

_BLOCKED_HOSTNAMES = frozenset(
    {
        "localhost",
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",  # AWS-style alias
    }
)
_BLOCKED_HOST_SUFFIXES = (".internal", ".local", ".localhost", ".svc", ".cluster.local")

# Headers a caller must never control on an outbound request.
_FORBIDDEN_HEADERS = frozenset(
    {
        "metadata-flavor",
        "x-google-metadata-request",
        "host",
        "connection",
        "proxy-authorization",
        "proxy-connection",
        "transfer-encoding",
        "te",
        "upgrade",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-real-ip",
    }
)


def is_public_ip(address: str) -> bool:
    """True only for globally routable unicast addresses."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(
        ip.is_global
        and not ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_reserved
        and not ip.is_unspecified
    )


def _parse(url: str):
    if not isinstance(url, str) or not url.strip():
        raise UnsafeOutboundRequestError("URL is empty")
    if any(ch in url for ch in ("\r", "\n", "\t", " ", "\\")):
        raise UnsafeOutboundRequestError("URL contains forbidden characters")
    parts = urlsplit(url.strip())
    scheme = (parts.scheme or "").lower()
    if scheme not in ALLOWED_SCHEMES:
        raise UnsafeOutboundRequestError("Only https:// URLs are allowed")
    if parts.username is not None or parts.password is not None:
        raise UnsafeOutboundRequestError("Credentials in URL are not allowed")
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise UnsafeOutboundRequestError("URL has no host")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeOutboundRequestError("Invalid port") from exc
    if port not in ALLOWED_PORTS:
        raise UnsafeOutboundRequestError("Only the default https port (443) is allowed")
    return host, port


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def check_url_syntax(url: str) -> str:
    """Static validation (no DNS). Returns the stripped URL or raises."""
    host, _ = _parse(url)
    if host in _BLOCKED_HOSTNAMES or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise UnsafeOutboundRequestError("Internal host names are not allowed")
    if _is_ip_literal(host) and not is_public_ip(host):
        raise UnsafeOutboundRequestError("Private, loopback or link-local addresses are not allowed")
    if "." not in host and not _is_ip_literal(host):
        raise UnsafeOutboundRequestError("Single-label host names are not allowed")
    return url.strip()


def _resolve(host: str, port: Optional[int]) -> Iterable[str]:
    infos = socket.getaddrinfo(host, port or 443, proto=socket.IPPROTO_TCP)
    return {info[4][0] for info in infos}


def validate_outbound_url(url: str) -> str:
    """Full validation right before sending: syntax + every resolved IP is public."""
    clean = check_url_syntax(url)
    host, port = _parse(clean)
    if _is_ip_literal(host):
        return clean
    try:
        addresses = _resolve(host, port)
    except (socket.gaierror, UnicodeError, OSError) as exc:
        raise UnsafeOutboundRequestError("Host name could not be resolved") from exc
    if not addresses:
        raise UnsafeOutboundRequestError("Host name could not be resolved")
    for address in addresses:
        if not is_public_ip(address):
            raise UnsafeOutboundRequestError("Host resolves to a non-public address")
    return clean


def validate_outbound_headers(headers: Optional[Mapping[str, str]]) -> dict:
    """Reject headers that could reach metadata servers or smuggle requests."""
    result: dict = {}
    for name, value in (headers or {}).items():
        key = str(name).strip()
        if key.lower() in _FORBIDDEN_HEADERS:
            raise UnsafeOutboundRequestError(f"Header '{key}' is not allowed")
        if any(ch in key + str(value) for ch in ("\r", "\n")):
            raise UnsafeOutboundRequestError("Header contains forbidden characters")
        result[key] = str(value)
    return result
