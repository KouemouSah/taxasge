"""Webhook SSRF: write-time validation (Pydantic) + send-time guard (services)."""

import asyncio
from datetime import datetime, timezone

import httpx
import pytest
from pydantic import ValidationError

from app.modules.communications.models.webhook import (
    WebhookCreate,
    WebhookResponse,
    WebhookUpdate,
)
from app.modules.communications.services.webhook_service import WebhookService
from app.modules.communications.services.whatsapp_service import WhatsAppService

METADATA_TOKEN_URL = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"


def _create_payload(**overrides):
    payload = {
        "name": "WhatsApp",
        "webhook_type": "whatsapp",
        "endpoint_url": "https://graph.facebook.com/v19.0/1/messages",
        "http_method": "POST",
        "headers": {"Content-Type": "application/json"},
    }
    payload.update(overrides)
    return payload


def test_create_rejects_exact_incident_payload():
    with pytest.raises(ValidationError):
        WebhookCreate(**_create_payload(endpoint_url=METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"}))


@pytest.mark.parametrize("url", [METADATA_TOKEN_URL, "https://metadata.google.internal/x", "http://example.com/x"])
def test_create_rejects_unsafe_urls(url):
    with pytest.raises(ValidationError):
        WebhookCreate(**_create_payload(endpoint_url=url))


def test_create_rejects_metadata_header():
    with pytest.raises(ValidationError):
        WebhookCreate(**_create_payload(headers={"Metadata-Flavor": "Google"}))


def test_create_rejects_metadata_header_via_api_key_header_name():
    with pytest.raises(ValidationError):
        WebhookCreate(**_create_payload(auth_type="api_key", auth_config={"api_key": "x", "api_key_header": "Metadata-Flavor"}))


def test_update_rejects_unsafe_url_and_header():
    with pytest.raises(ValidationError):
        WebhookUpdate(endpoint_url=METADATA_TOKEN_URL)
    with pytest.raises(ValidationError):
        WebhookUpdate(headers={"Metadata-Flavor": "Google"})
    assert WebhookUpdate(name="only-name").endpoint_url is None


def test_create_accepts_public_https():
    assert WebhookCreate(**_create_payload()).endpoint_url.startswith("https://")


def _legacy_row(**overrides):
    """A row written before validation existed (the 11 quarantined rows)."""
    data = dict(
        id=1,
        name="pentest-i2523-dump",
        webhook_type="whatsapp",
        endpoint_url=METADATA_TOKEN_URL,
        http_method="GET",
        headers={"Metadata-Flavor": "Google"},
        created_at=datetime.now(timezone.utc),
    )
    data.update(overrides)
    return data


def test_response_model_still_reads_quarantined_rows():
    # Listing webhooks must not 500 because of legacy/evidence rows.
    assert WebhookResponse(**_legacy_row()).endpoint_url == METADATA_TOKEN_URL


class _ExplodingClient:
    """Any instantiation means a request would have left the server."""

    def __init__(self, *args, **kwargs):
        raise AssertionError("outbound HTTP attempted despite egress policy")


def test_webhook_service_never_sends_to_metadata(monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", _ExplodingClient)
    service = WebhookService.__new__(WebhookService)  # no DB needed for _execute_webhook
    result = asyncio.run(service._execute_webhook(WebhookResponse(**_legacy_row()), {"test": True}, "test_event"))
    assert result["success"] is False
    assert "Blocked by outbound security policy" in result["error_message"]
    assert "response_body" not in result


def test_webhook_service_blocks_header_even_with_public_url(monkeypatch):
    monkeypatch.setattr(httpx, "AsyncClient", _ExplodingClient)
    service = WebhookService.__new__(WebhookService)
    row = WebhookResponse(**_legacy_row(endpoint_url="https://93.184.216.34/x"))
    result = asyncio.run(service._execute_webhook(row, {}, "test_event"))
    assert result["success"] is False


def test_whatsapp_service_never_sends_to_metadata():
    service = WhatsAppService.__new__(WhatsAppService)

    class _Client:
        is_closed = False

        async def post(self, *args, **kwargs):
            raise AssertionError("outbound HTTP attempted despite egress policy")

    async def _client():
        return _Client()

    service._get_http_client = _client
    webhook = {"id": 7, "endpoint_url": METADATA_TOKEN_URL, "headers": {}, "auth_type": None, "auth_config": {}}
    result = asyncio.run(service._execute_whatsapp_request(webhook, {"to": "+240222123456"}, "test_event"))
    assert result["success"] is False
    assert "Blocked by outbound security policy" in result["error"]
