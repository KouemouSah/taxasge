"""Client IP behind Cloud Run: never the proxy, never the forgeable first XFF entry."""
import re
from pathlib import Path

import pytest
from starlette.requests import Request

from app.core.client_ip import client_ip_from_scope, get_client_ip, resolve_client_ip

CLOUD_RUN_PEER = "169.254.169.126"  # measured on staging 2026-12-16


@pytest.mark.parametrize("xff,hops,expected", [
    ("198.51.100.7", 1, "198.51.100.7"),                       # honest client, Cloud Run appended
    ("203.0.113.77, 198.51.100.7", 1, "198.51.100.7"),         # forged first entry ignored
    ("1.1.1.1, 2.2.2.2, 198.51.100.7", 1, "198.51.100.7"),
    ("203.0.113.77, 198.51.100.7, 34.110.1.2", 2, "198.51.100.7"),  # behind external LB
    ("2a01:e34::1", 1, "2a01:e34::1"),                          # IPv6 kept, normalised
    (" 198.51.100.7 ", 1, "198.51.100.7"),
])
def test_rightmost_trusted_entry(xff, hops, expected):
    assert resolve_client_ip(xff, CLOUD_RUN_PEER, hops) == expected


@pytest.mark.parametrize("xff", ["not-an-ip", "198.51.100.7, garbage", "", ",,"])
def test_invalid_trusted_entry_falls_back_to_peer(xff):
    assert resolve_client_ip(xff, "10.0.0.5", 1) == "10.0.0.5"


def test_fewer_entries_than_hops_uses_peer_not_forgeable_value():
    assert resolve_client_ip("203.0.113.77", "10.0.0.5", 2) == "10.0.0.5"


def test_no_header_no_peer():
    assert resolve_client_ip(None, None, 1) is None


def _req(xff=None, peer=CLOUD_RUN_PEER):
    headers = [(b"x-forwarded-for", xff.encode())] if xff else []
    return Request({"type": "http", "headers": headers, "client": (peer, 1234)})


def test_request_helper_ignores_proxy_and_spoof():
    assert get_client_ip(_req("203.0.113.77, 198.51.100.7")) == "198.51.100.7"
    assert get_client_ip(None) is None


def test_scope_helper_matches_request_helper():
    scope = {"type": "http", "headers": [(b"X-Forwarded-For", b"203.0.113.77, 198.51.100.7")],
             "client": (CLOUD_RUN_PEER, 1)}
    assert client_ip_from_scope(scope) == "198.51.100.7"


def test_rate_limit_and_telemetry_use_the_shared_helper():
    from app.core.rate_limit import _client_ip
    from app.core.request_telemetry_middleware import _get_client_ip

    assert _client_ip(_req("203.0.113.77, 198.51.100.7")) == "198.51.100.7"
    assert _get_client_ip({"headers": [(b"x-forwarded-for", b"203.0.113.77, 198.51.100.7")],
                           "client": (CLOUD_RUN_PEER, 1)}) == "198.51.100.7"


APP = Path(__file__).resolve().parents[2] / "app"
ALLOWED = {"core/client_ip.py"}


def test_no_module_reads_the_client_ip_directly():
    offenders = []
    pattern = re.compile(r"\.client\.host|forwarded-for[\"']?[^\n]*split\(\s*[\"'],[\"']\s*\)\s*\[\s*0\s*\]",
                         re.IGNORECASE)
    for path in APP.rglob("*.py"):
        rel = path.relative_to(APP).as_posix()
        if rel in ALLOWED:
            continue
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line) and not line.lstrip().startswith("#"):
                offenders.append(f"{rel}:{n}")
    assert offenders == [], "use app.core.client_ip.get_client_ip(): " + ", ".join(offenders)


# --- the rate-limit helpers really run (regression: a local variable named like the
# imported helper made Python raise UnboundLocalError on every call) ------------

def _xff_request(path="/api/v1/public/x"):
    return Request({"type": "http", "method": "GET", "path": path, "query_string": b"",
                    "headers": [(b"x-forwarded-for", b"203.0.113.77, 198.51.100.7")],
                    "client": (CLOUD_RUN_PEER, 1), "server": ("testserver", 443), "scheme": "https"})


def test_homepage_and_company_rate_limits_key_on_real_client(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from app.modules.companies.api import company_public_routes
    from app.modules.homepage.api import homepage_routes

    seen = AsyncMock(return_value=(True, 10))
    monkeypatch.setattr(homepage_routes, "check_rate_limit", seen)
    monkeypatch.setattr(company_public_routes, "check_rate_limit", seen)
    asyncio.run(homepage_routes.enforce_rate_limit(_xff_request(), 60, 60))
    asyncio.run(company_public_routes._check_public_rate_limit(_xff_request()))
    keys = [c.args[0] for c in seen.await_args_list]
    assert keys == ["198.51.100.7", "public_dir:198.51.100.7"]


def test_no_function_shadows_get_client_ip():
    import ast

    offenders = []
    for path in APP.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for t in targets:
                    if isinstance(t, ast.Name) and t.id == "get_client_ip":
                        offenders.append(f"{path.relative_to(APP).as_posix()}:{node.lineno}")
    assert offenders == []
