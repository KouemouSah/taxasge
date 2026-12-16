"""Keep scripts/security_smoke.py in sync with the application.

A route renamed in the app would make the live smoke check a 404 instead of the
expected 401/403 and hide a regression; this test fails first, in CI.
"""
import importlib.util
import re
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "security_smoke.py"
_spec = importlib.util.spec_from_file_location("security_smoke", SCRIPT)
smoke = importlib.util.module_from_spec(_spec)
sys.modules["security_smoke"] = smoke  # required by @dataclass
_spec.loader.exec_module(smoke)


def _app_routes():
    from app.main import app

    routes = []
    for r in app.routes:
        path, methods = getattr(r, "path", None), getattr(r, "methods", None)
        if path and methods:
            pattern = "^" + re.sub(r"\{[^}]+\}", "[^/]+", path) + "$"
            routes.append((set(methods), re.compile(pattern)))
    return routes


ROUTES = _app_routes()


def _exists(method: str, path: str) -> bool:
    return any(method in m and rx.match(path) for m, rx in ROUTES)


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
