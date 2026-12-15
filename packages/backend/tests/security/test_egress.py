"""Outbound request guard (app.core.egress) — SSRF protection."""

import socket

import pytest

from app.core.egress import (
    UnsafeOutboundRequestError,
    check_url_syntax,
    is_public_ip,
    validate_outbound_headers,
    validate_outbound_url,
)

# Exact payloads used on 2026-12-14 + classic bypass variants.
BLOCKED_URLS = [
    "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token",
    "https://169.254.169.254/computeMetadata/v1/project/project-id",
    "https://metadata.google.internal/computeMetadata/v1/",
    "https://metadata/computeMetadata/v1/",
    "https://localhost/admin",
    "https://127.0.0.1/",
    "https://[::1]/",
    "https://[::ffff:169.254.169.254]/",
    "https://10.0.0.5/",
    "https://192.168.1.1/",
    "https://172.16.0.1/",
    "https://0.0.0.0/",
    "https://user:pass@example.com/",
    "https://example.com:8443/",
    "ftp://example.com/",
    "file:///etc/passwd",
    "gopher://example.com/",
    "https://redis.internal/",
    "https://intranet/",
    "https://exa mple.com/",
    "https://example.com/\r\nHost: evil",
    "",
]


@pytest.mark.parametrize("url", BLOCKED_URLS)
def test_check_url_syntax_blocks_internal_and_unsafe(url):
    with pytest.raises(UnsafeOutboundRequestError):
        check_url_syntax(url)


@pytest.mark.parametrize(
    "url",
    ["https://graph.facebook.com/v19.0/123/messages", "https://api.whatsapp.com/v1/messages", "https://example.com:443/x"],
)
def test_check_url_syntax_allows_public_https(url):
    assert check_url_syntax(url) == url


def _fake_resolver(mapping):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        if host not in mapping:
            raise socket.gaierror("no such host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port)) for ip in mapping[host]]
    return fake_getaddrinfo


def test_validate_outbound_url_blocks_dns_pointing_inside(monkeypatch):
    # DNS-rebinding style: a public-looking name resolving to the metadata IP.
    monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver({"evil.example.com": ["169.254.169.254"]}))
    with pytest.raises(UnsafeOutboundRequestError):
        validate_outbound_url("https://evil.example.com/token")


def test_validate_outbound_url_blocks_if_any_address_is_private(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver({"mixed.example.com": ["93.184.216.34", "10.1.2.3"]}))
    with pytest.raises(UnsafeOutboundRequestError):
        validate_outbound_url("https://mixed.example.com/")


def test_validate_outbound_url_unresolvable_is_blocked(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver({}))
    with pytest.raises(UnsafeOutboundRequestError):
        validate_outbound_url("https://does-not-exist.example.com/")


def test_validate_outbound_url_allows_public(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_resolver({"api.partner.com": ["93.184.216.34"]}))
    assert validate_outbound_url("https://api.partner.com/hook") == "https://api.partner.com/hook"


@pytest.mark.parametrize(
    "headers",
    [
        {"Metadata-Flavor": "Google"},
        {"metadata-flavor": "Google"},
        {"X-Google-Metadata-Request": "True"},
        {"Host": "metadata.google.internal"},
        {"X-Forwarded-For": "127.0.0.1"},
        {"X-Custom": "a\r\nMetadata-Flavor: Google"},
    ],
)
def test_validate_outbound_headers_blocks(headers):
    with pytest.raises(UnsafeOutboundRequestError):
        validate_outbound_headers(headers)


def test_validate_outbound_headers_allows_normal():
    assert validate_outbound_headers({"Content-Type": "application/json", "X-API-Key": "k"}) == {
        "Content-Type": "application/json",
        "X-API-Key": "k",
    }


@pytest.mark.parametrize(
    "ip,expected",
    [("8.8.8.8", True), ("169.254.169.254", False), ("10.0.0.1", False), ("::1", False), ("::ffff:127.0.0.1", False)],
)
def test_is_public_ip(ip, expected):
    assert is_public_ip(ip) is expected
