"""
Phase E3/E4 (plan PAYMENTS_SCOPE_VERIFICATION_2026-12-17) — cash remittance,
count, booking, arqueo report and daily cash journal.

Live behaviour (counter/field scenarios, triggers, registry, journal totals)
is checked against the dev database in a rolled-back transaction; these
tests pin the invariants that must never regress.
"""

import contextlib
import inspect
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.modules.inspections.services.field_scope import FIELD_ERROR_MESSAGES
from app.modules.payments.api import cash_routes
from app.modules.payments.services import cash_remittance_service as crs
from app.modules.payments.services.cash_session_service import (
    CashConflictError,
    CashError,
    CashScopeError,
)

ROOT = Path(__file__).resolve().parents[2]
MIGRATION = (ROOT / "database" / "migrations" / "352_cash_remittance.sql").read_text(encoding="utf-8")
DENOMS = {"notes": [10000, 5000, 2000, 1000, 500], "coins": [500, 100, 50, 25, 10, 5, 2, 1]}
SECRET = "k" * 40


@pytest.fixture(autouse=True)
def _secret(monkeypatch):
    from app.modules.payments.services import payment_slip_service
    monkeypatch.setattr(payment_slip_service, "_get_verification_secret", lambda: SECRET)


class FakeConn:
    """asyncpg stand-in: routes fetch*/execute by SQL substring."""

    def __init__(self, rows=None, vals=None, many=None):
        self.rows = rows or {}
        self.vals = vals or {}
        self.many = many or {}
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
        self.executed.append((sql, args))
        return self._match(self.rows, sql)

    async def fetchval(self, sql, *args):
        self.executed.append((sql, args))
        return self._match(self.vals, sql)

    async def fetch(self, sql, *args):
        return self._match(self.many, sql) or []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "OK"


def _session(**over):
    row = {
        "id": uuid4(), "session_number": "CJ-TEST-0001", "agent_id": uuid4(),
        "entity_code": "TESORO", "treasury_location_id": None, "kind": "counter",
        "status": "remitted", "opening_float": Decimal("5000"),
        "expected_cash": Decimal("20000"), "expected_check": Decimal("30000"),
        "check_count": 1,
    }
    row.update(over)
    return row


# ------------------------------------------------------------ billetage

def test_billetage_total_notes_and_coins_apart():
    norm, total = crs.billetage_total(
        {"notes": {"10000": 2, "500": 1}, "coins": {"500": 3, "1": 0}}, DENOMS,
    )
    assert total == Decimal("22000")
    assert norm == {"notes": {"10000": 2, "500": 1}, "coins": {"500": 3}}


@pytest.mark.parametrize("bad", [
    {"notes": {"3000": 1}},                 # not a configured note
    {"coins": {"10000": 1}},                # a note is not a coin
    {"notes": {"1000": -1}},                # negative
    {"notes": {"1000": "x"}},               # not a number
    {"notes": {"1000": 10_000_000}},        # absurd
    {"notes": [1000]},                      # wrong shape
    {"bills": {"1000": 1}},                 # unknown group
    "1000",
])
def test_billetage_rejects_bad_input(bad):
    with pytest.raises(CashError) as exc:
        crs.billetage_total(bad, DENOMS)
    assert exc.value.code == "CASH_INVALID_DENOMINATION"


def test_variance_includes_float_and_keeps_cheques_apart():
    s = _session()
    v = crs.variance_of(s, Decimal("25000"), Decimal("30000"), 1)
    assert v["expected_cash"] == Decimal("25000")
    assert v["variance_cash"] == 0 and v["variance_check"] == 0
    assert crs.within_tolerance(v, 0)
    # A cheque surplus cannot hide a cash shortage.
    v = crs.variance_of(s, Decimal("24000"), Decimal("31000"), 1)
    assert v["variance"] == 0 and not crs.within_tolerance(v, 0)
    assert crs.within_tolerance(v, 1000)
    # Same amount but a cheque missing → discrepancy.
    v = crs.variance_of(s, Decimal("25000"), Decimal("30000"), 0)
    assert not crs.within_tolerance(v, 1_000_000)


# ------------------------------------------------------------ QR

def test_remit_qr_round_trip_and_forgery():
    payload = crs.remit_qr_payload("CJ-TEST-0001")
    assert payload.startswith("FACILCASH|CJ-TEST-0001|")
    assert crs.parse_remit_qr(payload) == "CJ-TEST-0001"
    forged = payload[:-1] + ("0" if payload[-1] != "0" else "1")
    assert crs.parse_remit_qr(forged) is None
    assert crs.parse_remit_qr(payload.replace("CJ-TEST-0001", "CJ-TEST-0002")) is None
    for junk in (None, 12, "", "FACILPAY|x|y", "a" * 500, "FACILCASH||" + "0" * 24):
        assert crs.parse_remit_qr(junk) is None


def test_remit_qr_domain_differs_from_payment_slip():
    from app.modules.payments.services import payment_slip_service as pss
    assert crs._QR_DOMAIN == "facil-cashremit|v1|"
    assert crs._QR_DOMAIN != getattr(pss, "_DOMAIN", None)


# ------------------------------------------------------------ segregation / scope

@pytest.mark.asyncio
async def test_agent_never_counts_own_session():
    s = _session()
    with pytest.raises(CashScopeError) as exc:
        await crs.CashRemittanceService.assert_segregation(FakeConn(), s["agent_id"], s)
    assert exc.value.code == "CASH_SELF_COUNT"


@pytest.mark.asyncio
async def test_validator_or_collector_of_a_payment_cannot_count():
    s = _session()
    conn = FakeConn(vals={"cash_session_payments l": 1})
    with pytest.raises(CashScopeError):
        await crs.CashRemittanceService.assert_segregation(conn, uuid4(), s)
    sql = conn.executed[-1][0]
    assert "l.created_by" in sql and "ap.user_id" in sql and "sp.collected_by" in sql


@pytest.mark.asyncio
async def test_scope_fails_closed_for_non_supervisor():
    conn = FakeConn(vals={"FROM users u JOIN roles": "agent_tesoro", "FROM cash_sessions cs": None})
    with pytest.raises(CashScopeError):
        await crs.CashRemittanceService.assert_session_scope(conn, uuid4(), _session())


@pytest.mark.asyncio
async def test_admin_scope_is_global():
    conn = FakeConn(vals={"FROM users u JOIN roles": "admin"})
    await crs.CashRemittanceService.assert_session_scope(conn, uuid4(), _session())


def test_scope_sql_matches_entity_and_site():
    sql = crs.CashRemittanceService.scope_sql("$2")
    assert "se.code = cs.entity_code" in sql and "sup.is_supervisor" in sql
    assert "sup.entity_location_id = cs.treasury_location_id" in sql
    assert "is_main_office" in sql


# ------------------------------------------------------------ remit / count / resolve

@pytest.mark.asyncio
async def test_remit_by_another_user_is_indistinguishable_from_missing():
    s = _session(status="closed")
    conn = FakeConn(rows={"FOR UPDATE": s})
    with pytest.raises(crs.CashNotFoundError) as exc:
        await crs.CashRemittanceService.remit(conn, uuid4(), s["id"], denominations={})
    assert exc.value.code == "CASH_SESSION_NOT_FOUND"


@pytest.mark.asyncio
async def test_remit_twice_is_a_conflict():
    s = _session(status="remitted")
    conn = FakeConn(rows={"FOR UPDATE": s})
    with pytest.raises(CashConflictError):
        await crs.CashRemittanceService.remit(conn, s["agent_id"], s["id"], denominations={})


@pytest.mark.asyncio
async def test_field_session_holds_no_cheques():
    s = _session(status="closed", kind="field")
    conn = FakeConn(rows={"FOR UPDATE": s})
    with pytest.raises(CashError) as exc:
        await crs.CashRemittanceService.remit(
            conn, s["agent_id"], s["id"], denominations={}, check_count=1,
            check_total=Decimal("1000"),
        )
    assert exc.value.code == "CASH_FIELD_NO_CHECKS"


@pytest.mark.asyncio
async def test_remit_replay_returns_first_result():
    s = _session()
    conn = FakeConn(vals={"role = 'declared'": s["id"]}, rows={"SELECT * FROM cash_sessions": s})
    out = await crs.CashRemittanceService.remit(
        conn, s["agent_id"], s["id"], denominations={}, client_key="k-1",
    )
    assert out["replayed"] is True
    assert not any("INSERT INTO cash_counts" in sql for sql, _ in conn.executed)


@pytest.mark.asyncio
async def test_remit_moves_payments_to_remitted(monkeypatch):
    s = _session(status="closed")

    async def settings(conn):
        return {"denominations": DENOMS, "variance_tolerance": 0}

    monkeypatch.setattr(crs.CashSessionService, "settings", staticmethod(settings))
    conn = FakeConn(rows={"FOR UPDATE": s, "UPDATE cash_sessions": {**s, "status": "remitted"}})
    out = await crs.CashRemittanceService.remit(
        conn, s["agent_id"], s["id"], denominations={"notes": {"10000": 2, "5000": 1}},
        check_count=1, check_total=Decimal("30000"),
    )
    assert out["session"]["status"] == "remitted"
    sqls = [sql for sql, _ in conn.executed]
    assert any("'declared'" in q and "INSERT INTO cash_counts" in q for q in sqls)
    assert any("accounting_status = 'remitted'" in q and "'pending_remittance'" in q for q in sqls)


@pytest.mark.asyncio
async def test_count_only_from_remitted_or_discrepancy():
    for status in ("open", "closed", "booked"):
        s = _session(status=status)
        conn = FakeConn(rows={"FOR UPDATE": s}, vals={"FROM users u JOIN roles": "admin"})
        with pytest.raises(CashConflictError):
            await crs.CashRemittanceService.count(conn, uuid4(), s["id"], denominations={})


@pytest.mark.asyncio
async def test_count_with_variance_goes_to_discrepancy(monkeypatch):
    s = _session()

    async def settings(conn):
        return {"denominations": DENOMS, "variance_tolerance": 0}

    booked = []

    async def book(*a, **k):
        booked.append(1)
        return []

    monkeypatch.setattr(crs.CashSessionService, "settings", staticmethod(settings))
    monkeypatch.setattr(crs.CashRemittanceService, "_book", staticmethod(book))
    conn = FakeConn(
        rows={"FOR UPDATE": s, "UPDATE cash_sessions": {**s, "status": "discrepancy"}},
        vals={"FROM users u JOIN roles": "admin", "COALESCE(MAX(count_no)": 1},
    )
    out = await crs.CashRemittanceService.count(
        conn, uuid4(), s["id"], denominations={"notes": {"10000": 2}},
        check_count=1, check_total=Decimal("30000"),
    )
    assert not booked and out["booked"] is False
    assert out["variance"] == -5000.0 and out["first_discrepancy"] is True
    upd = next(q for q, _ in conn.executed if "SET status = 'discrepancy'" in q)
    assert "escalated_at = COALESCE(escalated_at, NOW())" in upd


@pytest.mark.asyncio
async def test_exact_count_books(monkeypatch):
    s = _session()

    async def settings(conn):
        return {"denominations": DENOMS, "variance_tolerance": 0}

    calls = []

    async def book(conn, session, counter, cash, check, n, var, **kw):
        calls.append((cash, check, n, kw))
        return []

    monkeypatch.setattr(crs.CashSessionService, "settings", staticmethod(settings))
    monkeypatch.setattr(crs.CashRemittanceService, "_book", staticmethod(book))
    conn = FakeConn(
        rows={"FOR UPDATE": s, "SELECT * FROM cash_sessions": {**s, "status": "booked"}},
        vals={"FROM users u JOIN roles": "admin", "COALESCE(MAX(count_no)": 1},
    )
    out = await crs.CashRemittanceService.count(
        conn, uuid4(), s["id"], denominations={"notes": {"10000": 2, "5000": 1}},
        check_count=1, check_total=Decimal("30000"),
    )
    assert out["booked"] is True
    assert calls == [(Decimal("25000"), Decimal("30000"), 1, {"justification": None, "resolver": None})]


@pytest.mark.asyncio
async def test_resolution_needs_justification_and_another_supervisor():
    with pytest.raises(CashError) as exc:
        await crs.CashRemittanceService.resolve(FakeConn(), uuid4(), uuid4(), "short")
    assert exc.value.code == "REASON_REQUIRED"
    counter = uuid4()
    s = _session(status="discrepancy")
    last = {"counted_by": counter, "cash_total": Decimal("24000"),
            "check_total": Decimal("30000"), "check_count": 1}
    conn = FakeConn(rows={"FOR UPDATE": s, "role = 'counted'": last},
                    vals={"FROM users u JOIN roles": "admin"})
    with pytest.raises(CashScopeError) as exc:
        await crs.CashRemittanceService.resolve(conn, counter, s["id"], "accepted after a second review")
    assert exc.value.code == "CASH_RESOLVER_IS_COUNTER"
    conn = FakeConn(rows={"FOR UPDATE": _session(status="remitted")},
                    vals={"FROM users u JOIN roles": "admin"})
    with pytest.raises(CashConflictError):
        await crs.CashRemittanceService.resolve(conn, uuid4(), uuid4(), "accepted after a second review")


def test_booking_books_payments_freezes_session_and_registers_arqueo():
    src = inspect.getsource(crs.CashRemittanceService._book)
    assert "accounting_status = 'booked'" in src and "booked_at = NOW()" in src
    assert "status = 'booked'" in src
    assert 'ensure_document_code(conn, "cash_arqueo"' in src
    assert "_complete_field_payments" in src
    field = inspect.getsource(crs.CashRemittanceService._complete_field_payments)
    assert "on_payment_completed" in field and "FOR UPDATE OF sp" in field
    assert "WHERE id = $1 AND workflow_status = 'field_collected'" in field


# ------------------------------------------------------------ routes

def _route(path, method):
    for r in cash_routes.router.routes:
        if r.path == path and method in r.methods:
            return r
    raise AssertionError(f"{method} {path} missing")


@pytest.mark.parametrize("path,method", [
    ("/treasury/cash/sessions/{session_id}/remit", "POST"),
    ("/treasury/cash/sessions/{session_id}/remit-qr", "GET"),
    ("/treasury/cash/remittances", "GET"),
    ("/treasury/cash/remittances/lookup", "POST"),
    ("/treasury/cash/sessions/{session_id}", "GET"),
    ("/treasury/cash/sessions/{session_id}/count", "POST"),
    ("/treasury/cash/sessions/{session_id}/resolve", "POST"),
    ("/treasury/cash/sessions/{session_id}/arqueo.pdf", "GET"),
])
def test_e3_e4_routes_exist(path, method):
    _route(path, method)


def test_supervisor_routes_require_validate_permission():
    src = inspect.getsource(cash_routes)
    for fn in ("remittance_queue", "remittance_lookup", "count_session", "resolve_session"):
        body = inspect.getsource(getattr(cash_routes, fn))
        assert 'permission_required("cash_remittance.validate")' in body, fn
    for fn in ("remit_session", "remit_qr"):
        assert 'permission_required("cash_session.manage")' in inspect.getsource(getattr(cash_routes, fn))
    # Detail/PDF: own drawer, or scope + permission (same 404 otherwise).
    assert "cash_report.view" in src and "may_supervise=await _may_supervise(" in src


def test_request_models_validate():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        cash_routes.ResolveRequest(justification="short")
    with pytest.raises(ValidationError):
        cash_routes.RemitRequest(billetage={}, check_total=Decimal("-1"))
    with pytest.raises(ValidationError):
        cash_routes.LookupRequest(payload="x")
    ok = cash_routes.CountRequest(billetage={"notes": {"10000": 1}})
    assert ok.billetage.model_dump() == {"notes": {"10000": 1}, "coins": {}}


@pytest.mark.asyncio
async def test_after_count_notifies_and_issues_receipts(monkeypatch):
    sent, receipts = [], []

    async def publish(db, name, sid, targets):
        sent.append((name, tuple(targets)))
        return 1

    async def issue(db, ids):
        receipts.extend(ids)

    monkeypatch.setattr(crs.CashRemittanceService, "publish", staticmethod(publish))
    monkeypatch.setattr(cash_routes, "_issue_field_receipts", issue)
    sid = uuid4()
    await cash_routes._after_count(None, sid, {"booked": True, "field_payment_ids": ["p1"]})
    await cash_routes._after_count(None, sid, {"booked": False, "first_discrepancy": True})
    await cash_routes._after_count(None, sid, {"booked": False, "first_discrepancy": False})
    await cash_routes._after_count(None, sid, {"booked": True, "replayed": True})
    assert receipts == ["p1"]
    assert sent == [("CASH_SESSION_BOOKED", ("agent",)),
                    ("CASH_VARIANCE_DETECTED", ("agent", "escalation"))]


@pytest.mark.asyncio
async def test_detail_of_foreign_session_is_404_without_permission():
    s = {**_session(), "agent_name": "A", "site_name": None,
         "counted_by_name": None, "resolved_by_name": None}
    conn = FakeConn(rows={"FROM cash_sessions cs": s})
    with pytest.raises(crs.CashNotFoundError):
        await crs.CashRemittanceService.get_session(conn, uuid4(), s["id"], may_supervise=False)


@pytest.mark.asyncio
async def test_old_field_reconciliation_route_is_gone():
    from fastapi import HTTPException
    from app.modules.inspections.api import inspection_routes
    with pytest.raises(HTTPException) as exc:
        await inspection_routes.validate_field_reconciliation(
            uuid4(), current_user=SimpleNamespace(id=uuid4(), preferred_language="fr"), _=None,
        )
    assert exc.value.status_code == 410
    assert exc.value.detail["error_code"] == "CASH_FIELD_RECONCILE_MOVED"


def test_every_new_code_is_trilingual():
    for code in crs.REMIT_ERROR_MESSAGES:
        msgs = FIELD_ERROR_MESSAGES[code]
        assert len(msgs) == 3 and all(m.strip() for m in msgs), code


# ------------------------------------------------------------ events

def test_cash_events_mapped_without_user_prefs():
    from app.core.events import EventType
    from app.modules.communications.handlers import notification_handler as nh
    expected = {
        "CASH_SESSION_REMITTED": "cash_session_remitted",
        "CASH_VARIANCE_DETECTED": "cash_variance_detected",
        "CASH_SESSION_BOOKED": "cash_session_booked",
        "CASH_REMITTANCE_LATE": "cash_remittance_late",
    }
    for name, tpl in expected.items():
        cfg = nh.EVENT_NOTIFICATION_MAP[getattr(EventType, name)]
        assert cfg.template_code == tpl and cfg.requires_user_prefs is False
        assert f"'{tpl}'" in MIGRATION
    assert nh.EVENT_NOTIFICATION_MAP[EventType.CASH_VARIANCE_DETECTED].sms_template_code == "CASH_VARIANCE"
    assert "'CASH_VARIANCE'" in MIGRATION and "'CASH_LATE'" in MIGRATION


def test_cash_context_formats_amounts_and_skips_missing():
    from app.modules.communications.handlers.notification_handler import _cash_context
    ctx = _cash_context({"session_number": "CJ-1", "cash_variance": -1500,
                         "cash_expected_total": 1250000, "agent_name": None})
    assert ctx == {"session_number": "CJ-1", "variance": "-1 500", "expected_total": "1 250 000"}


# ------------------------------------------------------------ registry / arqueo

def test_arqueo_registered_and_public_summary_whitelisted():
    from app.modules.payments.services.cash_arqueo_service import arqueo_public_summary
    from app.modules.shared.services.document_registry import DOC_TYPES
    assert "cash_arqueo" in DOC_TYPES
    out = arqueo_public_summary({
        "kind": "counter", "payments_count": 3, "opening_float": 0,
        "expected_cash": 888000, "expected_check": 30000,
        "counted_cash": 888000, "counted_check": 30000, "variance": 0,
        "agent_id": uuid4(), "notes": "secret", "session_number": "CJ-1",
    }, "MALABO II")
    assert set(out) == {"site", "kind", "payments_count", "expected_total",
                        "counted_total", "variance", "currency"}
    assert out["expected_total"] == 918000.0


def test_registry_public_view_only_for_booked_sessions():
    from app.modules.shared.services import document_registry as dr
    src = inspect.getsource(dr.public_view)
    block = src[src.index('if doc_type == "cash_arqueo":'):src.index('if doc_type == "mission_report":')]
    assert 'row["status"] != "booked"' in block and "arqueo_public_summary" in block
    assert "full_name" not in block and "agent_id" not in block


def test_arqueo_pdf_renders(monkeypatch):
    from app.modules.payments.services import cash_arqueo_service as cas
    from app.modules.payments.services.receipt_service import receipt_service
    monkeypatch.setattr(receipt_service, "_generate_qr_code", lambda data: None)
    s = {**_session(status="booked"), "agent_name": "Agent <b>X</b>", "site_name": "MALABO II",
         "counted_by_name": "Sup", "resolved_by_name": None, "business_date": None,
         "opened_at": None, "closed_at": None, "remitted_at": None, "booked_at": None,
         "declared_cash": Decimal("25000"), "declared_check": Decimal("30000"),
         "counted_cash": Decimal("25000"), "counted_check": Decimal("30000"),
         "variance_cash": Decimal("0"), "variance_check": Decimal("0"),
         "payments_count": 2, "resolution_justification": None}
    data = {
        "session": s,
        "by_method": [{"method": "cash", "collections": 20000, "reversals": None, "net": 20000},
                      {"method": "check", "collections": 30000, "reversals": None, "net": 30000}],
        "by_beneficiary": [{"beneficiary": "TESORO", "name": "Tesoro", "amount": Decimal("50000")}],
        "declared": {"notes": {"10000": 2, "5000": 1}}, "counted": {"notes": {"10000": 2, "5000": 1}},
        "counts_done": 1, "verification_code": None,
    }
    for lang in ("es", "fr", "en"):
        pdf = cas.generate_arqueo_pdf(data, lang)
        assert pdf.startswith(b"%PDF")
    tpl = (ROOT / "app" / "modules" / "payments" / "templates" / "cash_arqueo.html").read_text(encoding="utf-8")
    assert "|safe" not in tpl  # autoescape stays effective


def test_beneficiary_split_is_pro_rata_with_collector_fallback():
    from app.modules.payments.services.cash_arqueo_service import BENEFICIARY_SQL
    assert "li.line_amount * a.part / a.whole" in BENEFICIARY_SQL
    assert "COALESCE(a.beneficiary, li.collector)" in BENEFICIARY_SQL
    assert "penalty_amount" in BENEFICIARY_SQL


# ------------------------------------------------------------ journal export

def test_cash_journal_export_registered():
    from app.modules.service_requests.api import admin_routes
    assert admin_routes.ExportType.CASH_JOURNAL.value == "cash_journal"
    src = inspect.getsource(admin_routes)
    assert '"cash_journal":    ["pdf", "xlsx", "csv", "json"]' in src
    assert "ADD VALUE IF NOT EXISTS 'cash_journal'" in MIGRATION
    assert "WHEN 'cash_journal' THEN 'CAJA'" in MIGRATION


@pytest.mark.asyncio
async def test_cash_journal_total_is_the_beneficiary_split():
    from app.modules.service_requests.services.treasury_export_service import TreasuryExportService
    svc = TreasuryExportService.__new__(TreasuryExportService)
    rows = [
        {"section": "session", "amount": 900.0, "expected": 1000.0},
        {"section": "beneficiary", "beneficiary": "A", "amount": 600.0},
        {"section": "beneficiary", "beneficiary": "B", "amount": 300.0},
    ]
    seen = {}

    async def write_json(data, export_id, total):
        seen["total"] = total
        return {"total_amount": total}

    svc._write_json = write_json
    await svc._generate_cash_journal_export(rows, "json", "x", None, None)
    assert seen["total"] == 900.0


# ------------------------------------------------------------ migration

def test_migration_352_is_idempotent_and_protective():
    assert MIGRATION.count("ADD COLUMN IF NOT EXISTS") >= 9
    assert "DROP TRIGGER IF EXISTS trg_cash_sessions_booked_immutable" in MIGRATION
    assert "DROP TRIGGER IF EXISTS trg_cash_counts_immutable" in MIGRATION
    assert "OLD.status = 'booked'" in MIGRATION
    assert MIGRATION.count("WHERE NOT EXISTS (SELECT 1 FROM") == 2
    # ALTER TYPE before the transaction block (enum value usable after commit)
    assert MIGRATION.index("ALTER TYPE export_type_enum") < MIGRATION.index("BEGIN;")
