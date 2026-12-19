"""CSV/XLSX formula injection and DB-template HTML escaping (security review of E3/E4)."""
from decimal import Decimal

from app.modules.service_requests.services.treasury_export_service import (
    TreasuryExportService, neutralize_formula,
)


def test_text_cells_starting_with_formula_chars_are_neutralised():
    for bad in ("=HYPERLINK(\"http://x\")", "+1+1", "-2+3", "@SUM(A1)", "\tx", "\rx"):
        assert neutralize_formula(bad) == "'" + bad
    assert neutralize_formula("Malabo II") == "Malabo II"
    assert neutralize_formula("") == ""


def test_format_value_keeps_numbers_numeric():
    svc = TreasuryExportService.__new__(TreasuryExportService)
    assert svc._format_value(Decimal("-500")) == "-500"
    assert svc._format_value(-12) == "-12"
    assert svc._format_value("=cmd") == "'=cmd"


def test_notification_handler_email_render_escapes_variables():
    from pathlib import Path
    from app.modules.communications.handlers import notification_handler as h
    src = Path(h.__file__).read_text(encoding="utf-8")
    block = src[src.index("async def _render_template"):src.index("async def _get_push_body")]
    assert "render_html_variables" in block
    assert 'html.replace("{{" + key + "}}", str(value))' not in block
