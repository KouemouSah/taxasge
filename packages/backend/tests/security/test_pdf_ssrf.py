"""xhtml2pdf resource loading: no network / no local file read from rendered HTML."""

import io
import socket
import urllib.request

import pytest
from xhtml2pdf import pisa  # hard dependency (requirements.txt) — never skip

from app.core.pdf_safety import BLANK_PIXEL_DATA_URI, safe_link_callback

PIXEL_PNG = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8/5+hHgAHggJ/PchI7wAAAABJRU5ErkJggg=="
)


@pytest.mark.parametrize(
    "uri",
    [
        "http://169.254.169.254/computeMetadata/v1/x.png",
        "https://example.com/logo.png",
        "file:///etc/passwd",
        "/etc/passwd",
        "C:\\Windows\\win.ini",
        "//evil.example.com/a.png",
    ],
)
def test_callback_replaces_non_data_uris(uri):
    assert safe_link_callback(uri, None) == BLANK_PIXEL_DATA_URI


def test_callback_keeps_data_uris():
    assert safe_link_callback(PIXEL_PNG, None) == PIXEL_PNG


def test_xhtml2pdf_render_makes_no_outbound_request(monkeypatch):
    attempts = []

    def deny_connection(address, *args, **kwargs):
        attempts.append(address)
        raise OSError("network disabled in test")

    def deny_urlopen(url, *args, **kwargs):
        attempts.append(url)
        raise OSError("network disabled in test")

    monkeypatch.setattr(socket, "create_connection", deny_connection)
    monkeypatch.setattr(urllib.request, "urlopen", deny_urlopen)

    html = (
        '<html><body><p>t</p>'
        '<img src="http://169.254.169.254/computeMetadata/v1/a.png"/>'
        '<link rel="stylesheet" href="http://169.254.169.254/x.css"/>'
        f'<img src="{PIXEL_PNG}"/></body></html>'
    )
    out = io.BytesIO()
    status = pisa.CreatePDF(io.BytesIO(html.encode()), dest=out, link_callback=safe_link_callback)
    assert status.err == 0
    assert out.getvalue().startswith(b"%PDF")
    assert attempts == []
