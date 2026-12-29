# -*- coding: utf-8 -*-
"""
No route may be unreachable because a path parameter declared before it
captures its path (routes match in declaration order).

Found 2026-12-29 by resolving every path of the schema through the real
router: GET /admin/users/search went to get_user(user_id="search") (422),
GET /documents/stats, GET /translations/system/languages and
GET /communications/sms-templates/health went to the item route, and
POST /webhooks/bank-configurations reached the PUBLIC bank webhook receiver
(bank_code="bank-configurations") instead of the admin endpoint.

FastAPI 0.168 includes routers lazily (_IncludedRouter), so app.routes does
not list the effective routes; the resolution goes through the router's own
matcher (_match), without running any endpoint. The two sanity cases fail
loudly if that internal API changes, so this test cannot pass vacuously.
"""
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).parent.parent.parent
sys.path.insert(0, str(BACKEND_ROOT))

from starlette.routing import Match  # noqa: E402

from app.main import app  # noqa: E402

try:  # noqa: E402
    from fastapi.routing import _IncludedRouter
except ImportError:  # older FastAPI: routers are flattened into app.routes
    _IncludedRouter = None


def _scope(path: str, method: str) -> dict:
    return {"type": "http", "method": method, "path": path, "root_path": "",
            "headers": [], "query_string": b"", "app": app}


def _resolve(routes, scope):
    """(route, path_params) of the route the router would run, or (None, None)."""
    for route in routes:
        if _IncludedRouter is not None and isinstance(route, _IncludedRouter):
            match, child, selected, context = route._match(scope)
            if match != Match.FULL:
                continue
            if isinstance(selected, _IncludedRouter):
                return _resolve([selected], scope)
            chosen = context.original_route if context is not None else selected
            return chosen, child.get("path_params", {})
        match, child = route.matches(scope)
        if match == Match.FULL:
            return route, child.get("path_params", {})
    return None, None


def test_resolver_sees_static_and_parameter_routes():
    route, params = _resolve(app.router.routes, _scope("/api/v1/admin/users/search", "GET"))
    assert route is not None and route.name == "search_users" and params == {}
    uid = "0b0f6a3e-1111-2222-3333-444455556666"
    route, params = _resolve(app.router.routes, _scope(f"/api/v1/admin/users/{uid}", "GET"))
    assert route is not None and route.name == "get_user" and params == {"user_id": uid}


def _static_operations():
    for path, operations in app.openapi()["paths"].items():
        if "{" in path:
            continue
        for method in operations:
            yield path, method.upper()


def test_no_static_route_is_captured_by_a_path_parameter():
    captured = []
    for path, method in _static_operations():
        route, params = _resolve(app.router.routes, _scope(path, method))
        if route is None:
            captured.append(f"{method} {path} -> no route")
        elif params:
            captured.append(f"{method} {path} -> {route.name} {params}")
    assert not captured, "Routes shadowed by an earlier path parameter:\n" + "\n".join(captured)


@pytest.mark.parametrize("path,method,expected", [
    ("/api/v1/webhooks/bank-configurations", "POST", "create_bank_configuration"),
    ("/api/v1/webhooks/bank-configurations", "GET", "list_bank_configurations"),
    ("/api/v1/documents/stats", "GET", None),
    ("/api/v1/translations/system/languages", "GET", None),
    ("/api/v1/communications/sms-templates/health", "GET", None),
])
def test_previously_shadowed_routes_reach_their_endpoint(path, method, expected):
    route, params = _resolve(app.router.routes, _scope(path, method))
    assert route is not None and params == {}
    if expected:
        assert route.name == expected
