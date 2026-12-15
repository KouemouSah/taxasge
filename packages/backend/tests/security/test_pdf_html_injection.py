"""HTML injection into PDF builders (stored/reflected tags fetched by xhtml2pdf)."""

from app.modules.service_requests.services.history_export_service import HistoryExportService

INJECTED = '<img src="http://169.254.169.254/computeMetadata/v1/x.png"/>'


def test_history_export_escapes_every_user_value():
    service = HistoryExportService.__new__(HistoryExportService)  # pure HTML builder, no DB
    entries = [
        {
            "action": "status_change",
            "source": "history",
            "previous_status": INJECTED,
            "new_status": INJECTED,
            "comment": INJECTED,
            "performer_name": INJECTED,
            "performed_at": None,
            "details": {},
        },
        {
            "action": "reassigned",
            "source": "assignment",
            "details": {"agent_name": INJECTED, "assignment_method": INJECTED, "reassigned_to_name": INJECTED},
        },
        {
            "action": "ocr_completed",
            "source": "ocr",
            "details": {"document_name": INJECTED, "extraction_confidence": 0.9},
        },
    ]
    request_info = {"reference": INJECTED, "workflow_code": INJECTED, "citizen_name": INJECTED, "current_status": INJECTED}
    html = service._generate_history_html(entries, request_info)
    assert "<img" not in html
    assert "&lt;img" in html


def test_analyst_pdf_alignments_are_allowlisted():
    from app.modules.service_requests.api.admin_routes import _build_analyst_pdf_html

    artifacts = [
        {
            "type": "table",
            "title": "t",
            "headers": ["a", "b"],
            "rows": [["1", "2"]],
            "alignments": ['left;"><img src="http://169.254.169.254/x"/><b x="', "right"],
        }
    ]
    html = _build_analyst_pdf_html("q", "a", artifacts, "2026-12-15")
    assert "169.254.169.254" not in html
    assert "<img" not in html
    assert "text-align:right" in html


def test_license_templates_autoescape():
    from app.modules.fiscal_services.services.license_pdf_service import LicensePDFService

    env = LicensePDFService()._env
    assert env is not None, "license templates must load in tests"
    # Old code: Environment(autoescape=False) -> not callable -> this fails.
    assert callable(env.autoescape)
    for name in ("license_certificate.html", "license_dossier_pdf.html"):
        assert env.autoescape(name) is True
        # The real template file compiles with autoescape on.
        assert env.get_template(name).environment is env
