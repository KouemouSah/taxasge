"""Debug endpoints: 404 when disabled (default), auth required when enabled."""

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import get_settings
from app.core.debug_guard import DEBUG_ENDPOINT_DEPENDENCIES


def _client():
    app = FastAPI()

    @app.get("/api/v1/debug/probe", dependencies=DEBUG_ENDPOINT_DEPENDENCIES)
    async def probe():
        return {"leak": "router list"}

    return TestClient(app)


def test_default_setting_is_disabled():
    assert get_settings().ENABLE_DEBUG_ENDPOINTS is False


def test_disabled_returns_404_even_with_any_authorization_header(monkeypatch):
    monkeypatch.setattr(get_settings(), "ENABLE_DEBUG_ENDPOINTS", False)
    client = _client()
    # 2026-12-14: the old guard accepted ANY Authorization header value.
    for headers in ({}, {"Authorization": "x"}, {"Authorization": "Bearer forged"}):
        response = client.get("/api/v1/debug/probe", headers=headers)
        assert response.status_code == 404
        assert "leak" not in response.text


def test_enabled_still_requires_valid_admin_token(monkeypatch):
    monkeypatch.setattr(get_settings(), "ENABLE_DEBUG_ENDPOINTS", True)
    client = _client()
    for headers in ({}, {"Authorization": "x"}, {"Authorization": "Bearer forged"}):
        response = client.get("/api/v1/debug/probe", headers=headers)
        assert response.status_code in (401, 403)
        assert "leak" not in response.text
