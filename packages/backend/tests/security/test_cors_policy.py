"""CORS origin policy: error responses must not reflect look-alike origins."""
import pytest

from app.core.cors_policy import cors_headers_for, is_allowed_origin


@pytest.mark.parametrize("origin", [
    "https://taxasge-dev.web.app",
    "https://taxasge.emacsah.com",
    "https://taxasge-dev--pr-82-abc123.web.app",
    "https://taxasge-frontend-staging--preview-1.run.app",
])
def test_legitimate_origins_allowed(origin):
    assert is_allowed_origin(origin, debug=False)
    assert cors_headers_for(origin, debug=False)["Access-Control-Allow-Origin"] == origin


@pytest.mark.parametrize("origin", [
    # suffix attacks: re.match accepted these (start-anchored only)
    "https://taxasge-dev--x.web.app.attacker.example",
    "https://taxasge-dev--x.web.appattacker.example",
    "https://taxasge-frontend-staging--x.run.app:8443",
    "https://taxasge-dev.web.app.attacker.example",
    "http://taxasge-dev.web.app",
    "https://evil.example",
    "null",
    "",
])
def test_lookalike_origins_rejected(origin):
    assert not is_allowed_origin(origin, debug=False)
    assert cors_headers_for(origin, debug=False) == {}


def test_localhost_only_in_debug():
    assert not is_allowed_origin("http://localhost:3000", debug=False)
    assert is_allowed_origin("http://localhost:3000", debug=True)


def test_error_handler_uses_shared_policy():
    from starlette.requests import Request

    from app.main import get_cors_headers

    def req(origin):
        return Request({"type": "http", "headers": [(b"origin", origin.encode())]})

    assert get_cors_headers(req("https://taxasge-dev--x.web.app.attacker.example")) == {}
    assert get_cors_headers(req("https://taxasge-dev.web.app"))["Access-Control-Allow-Origin"] \
        == "https://taxasge-dev.web.app"
