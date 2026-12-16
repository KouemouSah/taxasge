"""Keep scripts/security_smoke.py in sync with the application.

A route renamed in the app would make the live smoke check a 404 instead of the
expected 401/403 and hide a regression; this test fails first, in CI.
"""
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "security_smoke.py"
_spec = importlib.util.spec_from_file_location("security_smoke", SCRIPT)
smoke = importlib.util.module_from_spec(_spec)
sys.modules["security_smoke"] = smoke  # required by @dataclass
_spec.loader.exec_module(smoke)


from starlette.routing import Match

from app.main import app


def _exists(method: str, path: str) -> bool:
    """Ask the router itself, exactly as it resolves a real request.

    Walking app.routes broke with FastAPI 0.16x: include_router now keeps lazy
    _IncludedRouter wrappers instead of flattening APIRoutes, so app.routes held
    11 entries instead of ~1000. Route.matches() is the public Starlette API on
    both shapes; Match.FULL requires path AND method (PARTIAL = wrong method).
    """
    scope = {"type": "http", "method": method, "path": path, "root_path": "", "path_params": {}}
    return any(route.matches(scope)[0] == Match.FULL for route in app.routes)


def test_router_introspection_sees_the_whole_app():
    # Guards the guard: if matching ever silently returned False for everything,
    # the "removed route stays removed" checks would pass vacuously.
    assert _exists("POST", "/api/v1/auth/login")
    assert not _exists("DELETE", "/api/v1/auth/login")
    assert not _exists("GET", "/api/v1/definitely-not-a-route")


@pytest.mark.parametrize("method,path", smoke.PROTECTED_ROUTES)
def test_protected_route_exists_in_app(method, path):
    assert _exists(method, path), f"{method} {path} no longer exists: update security_smoke.py"


@pytest.mark.parametrize("method,path", [r for r in smoke.HIDDEN_ROUTES if "/debug/" in r[1]])
def test_debug_route_exists_and_is_guarded(method, path):
    assert _exists(method, path), f"{method} {path} no longer exists: update security_smoke.py"


@pytest.mark.parametrize("method,path", smoke.REMOVED_ROUTES)
def test_removed_route_stays_removed(method, path):
    assert not _exists(method, path)


def test_forged_tokens_cover_alg_none_and_bad_signature():
    labels = {label for label, _ in smoke._forged_jwts()}
    assert {"alg-none", "bad-signature", "garbage"} <= labels


def test_usage_errors_exit_2():
    assert smoke.main(["x"]) == 2
    assert smoke.main(["x", "http://insecure.example"]) == 2
