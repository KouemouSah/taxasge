"""
Phase L4 — instalment notifications (migration 348) and payment input rules.

* Tranche reminders / overdue notices / plan default use their own events
  (installment.*) and templates; the payload carries every template variable,
  the recipient's phone / user id / language (SMS + push) and a mobile deep
  link to the company screen.
* The notification handler now forwards the licence variables it used to drop
  ({{company_name}}, {{message}}, {{total_amount}}...), only when present, so a
  template never prints "None".
* GQ phone numbers: 9 digits with or without +240 (the old pattern required
  "24" and refused a bare national number).
"""

import asyncio
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.core.events import EventType
from app.modules.communications.handlers import notification_handler as nh
from app.modules.fiscal_services.services import licence_payment_service as lps
from app.modules.fiscal_services.services.licence_payment_service import LicencePaymentService

from tests.security.test_licence_single_payment_installments_l2_l3 import FakeConn

BACKEND = Path(__file__).resolve().parents[2]
MIGRATION = BACKEND / "database" / "migrations" / "348_installment_notification_templates.sql"
SQL = MIGRATION.read_text(encoding="utf-8")


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def published(monkeypatch):
    events = []
    monkeypatch.setattr(
        "app.core.events.EventBus.publish_nowait",
        lambda event, payload: events.append((event, payload)),
    )
    monkeypatch.setattr(lps.app_settings, "FRONTEND_URL", "https://facil.example/", raising=False)
    return events


def _row(**over):
    row = {
        "id": uuid4(), "seq": 2, "amount": Decimal("1250000"), "due_date": date(2027, 1, 18),
        "installments_count": 4, "plan_amount_paid": Decimal("1250000"),
        "plan_remaining": Decimal("3750001"), "license_id": uuid4(), "fiscal_year": 2026,
        "company_id": uuid4(), "legal_name": "ACME SL", "user_id": uuid4(),
        "email": "owner@example.test", "phone_number": "+240222123456",
        "first_name": "Ana", "last_name": "Obiang", "preferred_language": "fr",
    }
    row.update(over)
    return row


# ============================================================ service payloads

def test_reminder_payload_carries_template_variables_and_recipient(published):
    r = _row()
    conn = FakeConn(fetches={"FROM license_payment_installments i": [r]})
    assert run(LicencePaymentService._notify(conn, "reminder", 3)) == 1
    event, p = published[0]
    assert event is EventType.INSTALLMENT_REMINDER
    assert p["user_phone"] == "+240222123456" and p["user_id"] == str(r["user_id"])
    assert p["preferred_language"] == "fr"
    assert (p["installment_seq"], p["installments_count"]) == (2, 4)
    assert p["total_amount"] == 1250000.0 and p["plan_remaining"] == 3750001.0
    assert p["due_date"] == "18/01/2027"
    assert p["company_url"] == f"https://facil.example/fr/dashboard/empresas/{r['company_id']}"
    assert p["metadata"]["deep_link"] == f"facil://companies/{r['company_id']}"
    # the tranche is flagged so the daily job does not notify twice
    sql, args = conn.sql[-1]
    assert "SET reminder_sent_at = NOW()" in sql and args[0] == [r["id"]]


def test_overdue_notice_uses_overdue_event_and_flag(published):
    r = _row()
    conn = FakeConn(fetches={"FROM license_payment_installments i": [r]})
    run(LicencePaymentService._notify(conn, "overdue", 3))
    assert published[0][0] is EventType.INSTALLMENT_OVERDUE
    assert "i.status = 'overdue' AND i.overdue_notice_sent_at IS NULL" in conn.sql[0][0]
    assert "SET overdue_notice_sent_at = NOW()" in conn.sql[-1][0]


def test_unknown_language_falls_back_to_spanish(published):
    conn = FakeConn(fetches={"FROM license_payment_installments i": [_row(preferred_language="de")]})
    run(LicencePaymentService._notify(conn, "reminder", 3))
    assert published[0][1]["preferred_language"] == "es"
    assert "/es/dashboard/empresas/" in published[0][1]["company_url"]


def test_row_without_any_channel_is_flagged_not_published(published):
    r = _row(email=None, phone_number=None, user_id=None)
    conn = FakeConn(fetches={"FROM license_payment_installments i": [r]})
    assert run(LicencePaymentService._notify(conn, "reminder", 3)) == 1
    assert published == []
    assert conn.sql[-1][1][0] == [r["id"]]


def test_plan_default_notifies_the_remaining_balance(published):
    plan_id = uuid4()
    r = _row(id=plan_id)
    conn = FakeConn(fetches={"FROM license_payment_plans p": [r]})
    assert run(LicencePaymentService._notify_defaulted(conn, [plan_id])) == 1
    event, p = published[0]
    assert event is EventType.INSTALLMENT_PLAN_DEFAULTED
    assert p["plan_remaining"] == 3750001.0 and p["total_amount"] == 3750001.0
    assert conn.sql[0][1][0] == [plan_id]
    assert run(LicencePaymentService._notify_defaulted(FakeConn(), [])) == 0


def test_job_notifies_defaults_after_the_state_change():
    src = (BACKEND / "app/modules/fiscal_services/services/licence_payment_service.py").read_text(
        encoding="utf-8")
    job = src[src.index("async def run_installment_job"):src.index("def _owner_lateral")]
    tx_end = job.index("update_license_counters")
    assert job.index("_notify_defaulted(") > tx_end
    assert '"default_notices"' in job


# ============================================================ handler

def test_events_map_to_the_migration_templates():
    for event, code, sms in (
        (EventType.INSTALLMENT_REMINDER, "installment_reminder", "INSTALLMENT_REMINDER"),
        (EventType.INSTALLMENT_OVERDUE, "installment_overdue", "INSTALLMENT_OVERDUE"),
        (EventType.INSTALLMENT_PLAN_DEFAULTED, "installment_plan_defaulted", "INSTALLMENT_PLAN_DEFAULTED"),
    ):
        cfg = nh.EVENT_NOTIFICATION_MAP[event]
        assert cfg.template_code == code and cfg.sms_template_code == sms
        assert {c.value for c in cfg.channels} == {"email", "sms", "push"}
        assert f"'{code}'" in SQL and f"'{sms}'" in SQL


def test_context_forwards_licence_variables_only_when_present():
    handler = nh.NotificationEventHandler.__new__(nh.NotificationEventHandler)
    ctx = handler._build_template_context({
        "company_name": "ACME", "message": "m", "total_amount": 1250000.4,
        "plan_remaining": 3750001, "installment_seq": 2, "due_date": "18/01/2027",
        "metadata": {"deep_link": "facil://companies/x"},
    })
    assert ctx["company_name"] == "ACME" and ctx["message"] == "m"
    assert ctx["total_amount"] == "1 250 000" and ctx["plan_remaining"] == "3 750 001"
    assert ctx["deep_link"] == "facil://companies/x"
    bare = handler._build_template_context({"amount": 10})
    for key in ("company_name", "message", "total_amount", "installment_seq", "plan_remaining"):
        assert key not in bare  # SMS render must still refuse a missing variable


def test_every_placeholder_is_filled_by_the_payload():
    payload = LicencePaymentService._notification_payload(
        _row(), obligations_count=1, total_amount=1.0, installment_seq=1, installments_count=2,
        due_date="01/01/2027", plan_amount_paid=0.0, plan_remaining=1.0, message="m",
    )
    handler = nh.NotificationEventHandler.__new__(nh.NotificationEventHandler)
    ctx = handler._build_template_context(payload)
    placeholders = set(re.findall(r"\{\{(\w+)\}\}", SQL))
    assert placeholders, "migration has no placeholder"
    missing = {p for p in placeholders if ctx.get(p) is None}
    assert missing == set()


# ============================================================ migration

def test_migration_is_idempotent_and_keeps_admin_edits():
    assert SQL.count("ON CONFLICT (template_code) DO NOTHING") == 2
    assert SQL.strip().startswith("--") and "BEGIN;" in SQL and SQL.rstrip().endswith("COMMIT;")


def test_sms_bodies_fit_two_gsm7_segments():
    bodies = re.findall(r"'(FACIL:[^']*)'", SQL)
    assert len(bodies) == 9
    for body in bodies:
        rendered = re.sub(r"\{\{\w+\}\}", "X" * 20, body)  # long values
        assert all(ord(ch) < 128 for ch in body), body
        assert len(rendered) <= 306, (len(rendered), body)


# ============================================================ phone rule

@pytest.mark.parametrize("phone,ok", [
    ("222123456", True), ("+240222123456", True), ("240222123456", True),
    ("22212345", False), ("+33612345678", False), ("24222123456", False),
])
def test_gq_phone_rule_accepts_national_numbers(phone, ok):
    """One GQ phone rule for every payment route (F6b: app.core.phone)."""
    from app.core.phone import normalize_gq_phone
    assert (normalize_gq_phone(phone) is not None) is ok
    for route in ("bundle_workflow_routes.py", "license_payment_plan_routes.py"):
        src = (BACKEND / "app/modules/fiscal_services/api" / route).read_text(encoding="utf-8")
        assert "normalize_gq_phone(body.phone_number)" in src
        assert r"\d{9}" not in src


def test_db_email_variables_are_html_escaped():
    from app.modules.communications.services.email_service import EmailService
    tpl = '<p>{{company_name}}</p><a href="{{company_url}}">x</a>{{block_html}}'
    out = EmailService.render_html_variables(tpl, {
        "company_name": '<img src=x onerror=alert(1)>"Evil"',
        "company_url": 'https://x/" onclick="a',
        "block_html": "<b>ok</b>",
        "missing": None,
    })
    assert "<img" not in out and "&lt;img" in out
    assert 'onclick="a' not in out and "&quot; onclick=&quot;a" in out
    assert "<b>ok</b>" in out
