"""
Phase C / C5 — manual payment slip (comprobante) with an agent-only QR.

- the QR token is bound to the slip domain (a receipt token never validates);
- tampered references, tokens and garbage are rejected without raising;
- the download route is owner-only (same 404 for unknown and foreign ids)
  and only while the payment awaits agent validation (409 afterwards);
- the PDF renders.
"""

import hashlib
import hmac
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.modules.payments.api import payment_routes
from app.modules.payments.services import payment_slip_service as slip

SECRET = "unit-test-receipt-verification-secret"
OWNER = str(uuid4())
OTHER = str(uuid4())
PAYMENT_ID = str(uuid4())
REF = "PAY-2026-000123"


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    monkeypatch.setattr(slip, "_get_verification_secret", lambda: SECRET)


# ── token / QR ────────────────────────────────────────────────────────────

def test_qr_round_trip():
    payload = slip.slip_qr_payload(REF)
    assert payload.startswith("FACILPAY|" + REF + "|")
    assert "http" not in payload  # agent-only, not a public URL
    assert slip.parse_slip_qr(payload) == REF


@pytest.mark.parametrize("payload", [
    None, 42, "", "garbage", "FACILPAY|", "FACILPAY|PAY-1",
    "FACILPAY|PAY-2026-000124|" + "0" * 24,                    # forged token
    "OTHER|" + REF + "|" + "0" * 24,                           # wrong prefix
    "FACILPAY|" + "X" * 300,                                    # oversized
    "FACILPAY|" + REF + "|abc",                                 # short token
])
def test_garbage_is_rejected_without_raising(payload):
    assert slip.parse_slip_qr(payload) is None


def test_tampered_reference_or_token_rejected():
    good = slip.slip_qr_payload(REF)
    _, ref, token = good.split("|")
    assert slip.parse_slip_qr(f"FACILPAY|{ref}X|{token}") is None
    flipped = ("1" if token[0] != "1" else "2") + token[1:]
    assert slip.parse_slip_qr(f"FACILPAY|{ref}|{flipped}") is None


def test_receipt_style_token_never_validates_as_slip():
    """Same secret, different domain: a token computed like a receipt/other
    document token for the same reference must not open the slip lookup."""
    for msg in (REF, f"inspect-verify|receipt|{REF}", f"{REF}|0|"):
        other = hmac.new(SECRET.encode(), msg.encode(), hashlib.sha256).hexdigest()[:24]
        assert other != slip.slip_token(REF)
        assert slip.parse_slip_qr(f"FACILPAY|{REF}|{other}") is None


def test_missing_secret_rejects(monkeypatch):
    def boom():
        raise RuntimeError("no secret")
    monkeypatch.setattr(slip, "_get_verification_secret", boom)
    assert slip.parse_slip_qr("FACILPAY|" + REF + "|" + "0" * 24) is None


# ── route ─────────────────────────────────────────────────────────────────

def _row(**over):
    row = {
        "id": PAYMENT_ID, "user_id": OWNER, "payment_reference": REF,
        "total_amount": 15000, "currency": "XAF", "payment_method": "cash",
        "workflow_status": "pending_agent_review",
        "created_at": datetime.now(timezone.utc),
        "first_name": "Ana", "last_name": "Obiang", "preferred_language": "fr",
        "request_reference": "SRV-2026-00011", "workflow_code": "BUNDLE_PAYMENT",
        "workflow_name": "Pago agrupado", "location_name": "MALABO II",
        "location_address": None, "city": "Malabo",
    }
    row.update(over)
    return row


@pytest.fixture
def route_env(monkeypatch):
    state = {"row": _row()}

    async def fake_load(_db, _pid):
        return state["row"]

    async def allow(*_a, **_k):
        return True, 10

    import app.core.cache as cache_mod
    monkeypatch.setattr(slip, "load_slip_data", fake_load)
    monkeypatch.setattr(slip, "generate_slip_pdf", lambda data: b"%PDF-fake")
    monkeypatch.setattr(cache_mod, "check_rate_limit", allow)
    return state


@pytest.mark.asyncio
async def test_owner_downloads_pdf(route_env):
    resp = await payment_routes.download_payment_slip(PAYMENT_ID, SimpleNamespace(id=OWNER), db=None)
    assert resp.media_type == "application/pdf"
    assert resp.body == b"%PDF-fake"
    assert resp.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_foreign_and_unknown_payment_same_404(route_env):
    with pytest.raises(HTTPException) as foreign:
        await payment_routes.download_payment_slip(PAYMENT_ID, SimpleNamespace(id=OTHER), db=None)
    route_env["row"] = None
    with pytest.raises(HTTPException) as unknown:
        await payment_routes.download_payment_slip(PAYMENT_ID, SimpleNamespace(id=OWNER), db=None)
    assert foreign.value.status_code == unknown.value.status_code == 404
    assert foreign.value.detail == unknown.value.detail
    with pytest.raises(HTTPException) as bad_id:
        await payment_routes.download_payment_slip("not-a-uuid", SimpleNamespace(id=OWNER), db=None)
    assert bad_id.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("wf", ["completed", "rejected_by_agent", "field_collected", "expired"])
async def test_not_pending_is_409(route_env, wf):
    route_env["row"] = _row(workflow_status=wf)
    with pytest.raises(HTTPException) as exc:
        await payment_routes.download_payment_slip(PAYMENT_ID, SimpleNamespace(id=OWNER), db=None)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_rate_limited(route_env, monkeypatch):
    import app.core.cache as cache_mod

    async def deny(*_a, **_k):
        return False, 0
    monkeypatch.setattr(cache_mod, "check_rate_limit", deny)
    with pytest.raises(HTTPException) as exc:
        await payment_routes.download_payment_slip(PAYMENT_ID, SimpleNamespace(id=OWNER), db=None)
    assert exc.value.status_code == 429


# ── PDF ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("lang", ["es", "fr", "en", "de", None])
def test_pdf_renders(lang):
    pytest.importorskip("xhtml2pdf")
    pdf = slip.generate_slip_pdf(_row(preferred_language=lang))
    assert pdf.startswith(b"%PDF")


def test_detail_view_exposes_slip_id_only_while_pending():
    """The citizen page shows the button from `payment_slip_id`; the route
    sets it only for pending_agent_review (the download route re-checks)."""
    import inspect
    from app.modules.service_requests.api import routes as sr_routes
    from app.modules.service_requests.models.service_request import DetailViewResponse

    assert DetailViewResponse.model_fields["payment_slip_id"].default is None
    src = inspect.getsource(sr_routes)
    assert 'pay_row["workflow_status"] == "pending_agent_review"' in src
    assert "payment_slip_id=payment_slip_id" in src
