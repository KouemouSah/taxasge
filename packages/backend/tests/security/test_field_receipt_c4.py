"""
Phase C / C4 (plan PAYMENTS_SCOPE_VERIFICATION_2026-12-17) — official REC
receipt for field cash validated by a supervisor.

Before this change a field collection validated by a supervisor
(``/inspections/reconcile/supervisor/{id}/validate``) became ``completed``
with no official receipt: the payer only held the inspector's FLD reference,
which the public ``/verify/{receipt_number}`` endpoint cannot verify. The
treasury cash path and the field path now share ONE issuance function.
"""

import contextlib
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest

APP = Path(__file__).resolve().parents[2] / "app"


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


class FakeConn:
    """asyncpg stand-in: routes fetch*/execute by SQL substring."""

    def __init__(self, rows=None, vals=None):
        self.rows = rows or {}
        self.vals = vals or {}
        self.executed = []

    @contextlib.asynccontextmanager
    async def _tx(self):
        yield self

    def transaction(self, **_kw):
        return self._tx()

    @staticmethod
    def _match(table, sql):
        for key, value in table.items():
            if key in sql:
                return value(sql) if callable(value) else value
        return None

    async def fetchrow(self, sql, *args):
        return self._match(self.rows, sql)

    async def fetchval(self, sql, *args):
        return self._match(self.vals, sql)

    async def fetch(self, sql, *args):
        return []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "OK"


def _completed_payment(**over):
    row = {
        "id": uuid4(), "user_id": uuid4(), "service_request_id": uuid4(),
        "receipt_number": None, "receipt_url": None,
        "total_amount": 50000, "currency": "XAF",
        "paid_at": datetime.now(timezone.utc), "validated_at": datetime.now(timezone.utc),
        "status": "completed", "workflow_status": "completed",
    }
    row.update(over)
    return row


# ===================================================== shared issuance

@pytest.mark.asyncio
async def test_issue_is_idempotent_when_receipt_exists(monkeypatch):
    from app.modules.payments.services.receipt_service import receipt_service

    called = []

    async def _boom(*a, **k):
        called.append(1)
        raise AssertionError("must not regenerate")

    monkeypatch.setattr(receipt_service, "generate_and_store_receipt", _boom)
    db = FakeConn(rows={"FROM service_payments": _completed_payment(
        receipt_number="REC-2026-000042", receipt_url="https://x/r.pdf")})
    out = await receipt_service.issue_receipt_for_validated_payment(db, str(uuid4()), str(uuid4()))
    assert out == {"receipt_number": "REC-2026-000042", "receipt_url": "https://x/r.pdf", "pdf_bytes": None}
    assert not called
    assert not db.executed


@pytest.mark.asyncio
async def test_issue_generates_from_committed_row_with_validator(monkeypatch):
    from app.modules.payments.services.receipt_service import receipt_service

    seen = {}

    async def _gen(**kw):
        seen.update(kw)
        return {"receipt_number": "REC-2026-000007", "receipt_url": "u", "pdf_bytes": b"%PDF"}

    monkeypatch.setattr(receipt_service, "generate_and_store_receipt", _gen)
    validator_user = uuid4()
    payment = _completed_payment()
    db = FakeConn(rows={
        "FROM service_payments": payment,
        "FROM users WHERE id": {"email": "e", "preferred_language": "FR-fr"},
        "FROM service_requests sr": {"reference": "SR-1"},
        "FROM agent_profiles ap": {
            "user_id": validator_user, "first_name": "Ana", "last_name": "Obiang",
            "treasury_location_name": "Sede", "treasury_location_address": "a",
            "treasury_city": "Malabo", "treasury_phone": None, "entity_name": "AYTO",
        },
    })
    out = await receipt_service.issue_receipt_for_validated_payment(db, str(payment["id"]), str(uuid4()))
    assert out["receipt_number"] == "REC-2026-000007"
    assert out["pdf_bytes"] == b"%PDF"
    assert seen["validated_by"] == str(validator_user)
    assert seen["validated_by_name"] == "Ana Obiang"
    assert seen["language"] == "fr"
    assert seen["agent_location"]["entity_name"] == "AYTO"
    # paid_at of the committed row = what /verify/{receipt} checks.
    assert seen["validated_at"] == payment["paid_at"]


@pytest.mark.asyncio
async def test_issue_falls_back_to_counter_number_on_pdf_failure(monkeypatch):
    from app.modules.payments.services.receipt_service import receipt_service

    async def _fail(**kw):
        raise RuntimeError("storage down")

    monkeypatch.setattr(receipt_service, "generate_and_store_receipt", _fail)
    db = FakeConn(
        rows={"FROM service_payments": _completed_payment()},
        vals={"receipt_number_counters": 9},
    )
    out = await receipt_service.issue_receipt_for_validated_payment(db, str(uuid4()), str(uuid4()))
    assert out["receipt_number"] == f"REC-{datetime.now(timezone.utc).year}-000009"
    assert out["receipt_url"] is None
    updates = [sql for sql, _ in db.executed if "SET receipt_number" in sql]
    assert updates and "receipt_number IS NULL" in updates[0], "fallback must not overwrite"


@pytest.mark.asyncio
async def test_issue_unknown_payment_raises():
    from app.modules.payments.services.receipt_service import receipt_service

    with pytest.raises(ValueError):
        await receipt_service.issue_receipt_for_validated_payment(FakeConn(), str(uuid4()), str(uuid4()))


def test_receipt_language_normalisation():
    from app.modules.payments.services.receipt_service import receipt_language

    assert receipt_language(None) == "es"
    assert receipt_language({"preferred_language": "EN"}) == "en"
    assert receipt_language({"preferred_language": "de"}) == "es"


# ===================================================== treasury cash path

@pytest.mark.asyncio
async def test_manual_validation_uses_shared_issuance(monkeypatch):
    from app.modules.payments.services.receipt_service import receipt_service
    from app.modules.payments.services.processors.manual_processor import manual_processor

    calls = []

    async def _issue(db, payment_id, profile_id, validated_at=None):
        calls.append((payment_id, profile_id, validated_at))
        return {"receipt_number": "REC-2026-000100", "receipt_url": "u", "pdf_bytes": b"p"}

    monkeypatch.setattr(receipt_service, "issue_receipt_for_validated_payment", _issue)
    pending = _completed_payment(status="pending", workflow_status="pending_agent_review", batch_id=None)
    db = FakeConn(
        rows={"SELECT * FROM service_payments": pending, "UPDATE service_payments": _completed_payment()},
        vals={"SELECT user_id FROM agent_profiles": uuid4()},
    )
    pid, profile = str(uuid4()), str(uuid4())
    result = await manual_processor.validate_payment(db, pid, profile)
    assert result.paid is True
    assert result.receipt_number == "REC-2026-000100"
    assert result.receipt_pdf_bytes == b"p"
    assert calls and calls[0][0] == pid and calls[0][1] == profile


@pytest.mark.asyncio
async def test_manual_validation_survives_receipt_failure(monkeypatch):
    from app.modules.payments.services.receipt_service import receipt_service
    from app.modules.payments.services.processors.manual_processor import manual_processor

    async def _issue(*a, **k):
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(receipt_service, "issue_receipt_for_validated_payment", _issue)
    pending = _completed_payment(status="pending", workflow_status="pending_agent_review", batch_id=None)
    db = FakeConn(
        rows={"SELECT * FROM service_payments": pending, "UPDATE service_payments": _completed_payment()},
        vals={"SELECT user_id FROM agent_profiles": uuid4()},
    )
    result = await manual_processor.validate_payment(db, str(uuid4()), str(uuid4()))
    assert result.paid is True  # validation is durable even without a receipt
    assert result.receipt_number is None


def test_single_issuance_path():
    manual = _src("modules/payments/services/processors/manual_processor.py")
    assert "generate_and_store_receipt" not in manual
    assert "issue_receipt_for_validated_payment" in manual


# ===================================================== field cash path

def _field_route() -> str:
    src = _src("modules/inspections/api/inspection_routes.py")
    start = src.index("async def validate_field_reconciliation(")
    end = src.index("\n@router", start)
    return src[start:end]


def test_field_validation_issues_receipt_after_commit():
    body = _field_route()
    tx = body.index("async with db.transaction()")
    issue = body.index("issue_receipt_for_validated_payment(")
    # The issuance sits after the transaction block and its error handler,
    # i.e. at function indentation (4 spaces + try), not inside the tx.
    assert issue > body.index('raise HTTPException(status_code=500, detail="Reconciliation validation failed")')
    assert issue > tx
    assert 'str(ctx["agent_profile_id"])' in body[issue:issue + 200]


def test_field_validation_response_carries_receipt_and_keeps_fld_ref():
    body = _field_route()
    assert '"receipt_number": receipt_number' in body
    assert '"receipt_url": receipt_url' in body
    # The inspector's FLD reference on field_inspections is not overwritten.
    assert not re.search(r"UPDATE field_inspections[^\"]*payment_receipt_number", body)
