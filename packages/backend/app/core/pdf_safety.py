"""
Safe resource loading for xhtml2pdf (pisa).

xhtml2pdf fetches every <img src>, <link href> and CSS url() it meets, through
urllib (follows redirects, reads file:// and local paths). Any caller-influenced
text that reaches the HTML therefore becomes an SSRF / local file read.

All application PDF templates embed their images as ``data:`` URIs, so the
policy is strict: only ``data:`` URIs are loaded; anything else is replaced by
a 1x1 transparent GIF. Returning ``None``/``""`` is NOT enough — xhtml2pdf then
falls back to the original URI (verified on xhtml2pdf 0.2.17).

Usage: ``pisa.CreatePDF(src, dest=buf, link_callback=safe_link_callback)``
"""

from __future__ import annotations

from loguru import logger

__all__ = ["BLANK_PIXEL_DATA_URI", "safe_link_callback"]

BLANK_PIXEL_DATA_URI = "data:image/gif;base64,R0lGODlhAQABAAAAACH5BAEAAAAALAAAAAABAAEAAAIBRAA7"


def safe_link_callback(uri: str, rel: str | None = None) -> str:
    """xhtml2pdf link_callback: allow data: URIs only."""
    value = str(uri or "").strip()
    if value[:5].lower() == "data:":
        return value
    logger.warning("pdf_safety: blocked external resource in PDF render: {}", value[:120])
    return BLANK_PIXEL_DATA_URI
