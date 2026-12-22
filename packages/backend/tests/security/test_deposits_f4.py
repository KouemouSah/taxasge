"""
Phase F4 — cheque exclusion, bank deposits, statement reconciliation.

No database: a scripted connection answers by query fragment and records
every call. Events and storage are captured (zero outbound). The live
behaviour (migration 364 + full flow) is covered by a rolled-back
simulation on the dev database, not by these tests.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from app.modules.payments.services import treasury_common as tc
from app.modules.payments.services.bank_reconciliation_service import (
    BankReconciliationService as R,
)
from app.modules.payments.services.bank_reconciliation_service import (
    ReconciliationAccess,
    ReconciliationError,
)
from app.modules.payments.services.deposit_service import (
    DepositAccess,
    DepositError,
)
from app.modules.payments.services.deposit_service import DepositService as D

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"
MIGRATION = (BACKEND / "database" / "migrations" / "364_bank_deposits_statements.sql").read_text(
    encoding="utf-8")
TODAY = date(2026, 12, 22)


def run(coro):
    return asyncio.run(coro)


def _src(rel):
    return (APP / rel).read_text(encoding="utf-8")


class _Tx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        self.conn.tx_open += 1
        return self

    async def __aexit__(self, *exc):
        self.conn.tx_open -= 1
        if exc[0] is not None:
            self.conn.rollbacks += 1
        return False


class Conn:
    """Scripted connection: the first rule whose key is in the query answers
    (a value, an exception, or a callable(query, args))."""

    def __init__(self, rules=None):
        self.rules = rules or []
        self.calls = []
        self.tx_open = 0
        self.rollbacks = 0

    def transaction(self):
        return _Tx(self)

    def _answer(self, kind, query, args):
        self.calls.append((kind, " ".join(query.split()), args))
        for key, value in self.rules:
            if key in query:
                if isinstance(value, Exception):
                    raise value
                return value(query, args) if callable(value) else value
        return None

    async def fetchval(self, q, *a):
        return self._answer("val", q, a)

    async def fetchrow(self, q, *a):
        return self._answer("row", q, a)

    async def fetch(self, q, *a):
        return self._answer("fetch", q, a) or []

    async def execute(self, q, *a):
        self._answer("exec", q, a)
        return "UPDATE 3"

    async def executemany(self, q, records):
        self._answer("many", q, (records,))

    def sql(self, kind=None):
        return [c[1] for c in self.calls if kind is None or c[0] == kind]


A, B, C = uuid4(), uuid4(), uuid4()
ACC = uuid4()


def preparer(uid=A, entity="AYUNTAMIENTO"):
    return DepositAccess(user_id=uid, view_all=False, can_prepare=True, can_reconcile=False,
                         entity_code=entity)


def reconciler(uid=B):
    return DepositAccess(user_id=uid, view_all=True, can_prepare=False, can_reconcile=True,
                         entity_code=None)


def deposit(status="in_transit", **kw):
    d = {"id": uuid4(), "reference": "DEP-20261222-AYUNTAMI-ABC123", "entity_code": "AYUNTAMIENTO",
         "status": status, "expected_amount": Decimal("1000"), "confirmed_amount": None,
         "prepared_by": A, "carried_by": A, "destination_account_id": ACC,
         "prepared_at": datetime(2026, 12, 22, 8, tzinfo=timezone.utc), "prepared_on": TODAY}
    d.update(kw)
    return d


@pytest.fixture(autouse=True)
def no_side_effects(monkeypatch):
    """Zero outbound: events and storage are captured, never sent."""
    sent, uploads, deletes = [], [], []
    monkeypatch.setattr(tc, "publish", lambda ev, rows, meta: sent.append((ev, meta)) or len(rows))

    async def fake_upload(user_id, owner_id, prefix, filename, content, mime, error_cls):
        uploads.append((prefix, mime))
        return f"user-documents/{user_id}/{owner_id}/{prefix}"

    async def fake_delete(path):
        deletes.append(path)

    async def fake_today(conn):
        return TODAY

    monkeypatch.setattr(tc, "upload_document", fake_upload)
    monkeypatch.setattr(tc, "delete_document", fake_delete)
    monkeypatch.setattr(tc, "business_today", fake_today)
    monkeypatch.setattr(tc, "is_production", lambda: False)
    return {"sent": sent, "uploads": uploads, "deletes": deletes}


# ====================================================================== F4.0 cheques
class TestChequeExclusion:
    def test_manual_processor_offers_cash_only(self):
        from app.modules.payments.models.payment import PaymentMethod as PM
        from app.modules.payments.services.processors.registry import payment_processor_registry
        assert payment_processor_registry.accepts_manual(PM.CASH)
        assert not payment_processor_registry.accepts_manual(PM.CHECK)
        assert payment_processor_registry.get_methods_info()
        assert all("check" not in str(m).lower() for m in payment_processor_registry.get_methods_info())

    def test_batch_refuses_cheque(self):
        from app.modules.batch_requests.services.batch_persist_service import (
            BatchPersistError,
            BatchPersistService,
        )
        with pytest.raises(BatchPersistError) as e:
            BatchPersistService._validate_payment_method("check", None)
        assert e.value.code == "METHOD_NOT_AVAILABLE"
        method, manual = BatchPersistService._validate_payment_method("cash", None)
        assert manual and method.value == "cash"

    def test_initiate_payment_refuses_cheque(self):
        from app.modules.payments.models.payment import PaymentMethod as PM
        from app.modules.payments.services.processors.registry import payment_processor_registry
        assert PM.CHECK not in payment_processor_registry._processors
        assert "METHOD_NOT_AVAILABLE" in _src("modules/payments/services/processors/registry.py")

    def test_migration_deactivates_cheque_configuration(self):
        assert "UPDATE payment_method_configurations SET is_active = false" in " ".join(MIGRATION.split()) \
            or "SET is_active=false" in MIGRATION.replace(" ", "")
        assert "code = 'check'" in MIGRATION or "code='check'" in MIGRATION


# ====================================================================== migration
class TestMigration:
    def test_tables_and_guards(self):
        sql = " ".join(MIGRATION.split())
        for t in ("bank_deposits", "bank_deposit_sessions", "bank_statements", "bank_statement_lines",
                  "bank_deposit_events", "treasury_alert_log"):
            assert f"CREATE TABLE IF NOT EXISTS {t}" in sql
        for c in ("bd_four_eyes", "bd_four_eyes_statement", "bd_resolved", "bd_cancelled", "bsl_justified", "bsl_target",
                  "uq_bds_active_session", "uq_bsl_movement", "uq_bs_file_statement"):
            assert c in sql
        assert "'deposited'" in sql  # accounting_status
        # the sender is a cash handler in every four-eyes CHECK
        assert sql.count("confirmed_by IS DISTINCT FROM sent_by") == 2  # manual + statement
        assert "resolved_by <> prepared_by AND resolved_by IS DISTINCT FROM carried_by AND resolved_by IS DISTINCT FROM sent_by" in sql

    def test_permissions_menus_rules_templates(self):
        for s in ("treasury.prepare_deposit", "treasury.import_statement",
                  "/dashboard/agent/treasury/deposits", "/dashboard/agent/treasury/bank-reconciliation",
                  "DEPOSIT_MAX_BUSINESS_DAYS", "DEPOSIT_CONFIRM_DAYS", "DEPOSIT_MATCH_WINDOW_DAYS",
                  "RECONCILIATION_MAX_DAYS", "deposit_overdue", "deposit_discrepancy",
                  "reconciliation_backlog"):
            assert s in MIGRATION, s

    def test_code_registry_matches_migration(self):
        src = _src("modules/permissions/module_permissions/treasury_permissions.py")
        assert '"treasury.prepare_deposit"' in src and '"treasury.import_statement"' in src


# ====================================================================== helpers
class TestHelpers:
    def test_business_days(self):
        fri = date(2026, 12, 18)
        assert tc.business_days_between(fri, date(2026, 12, 21)) == 1  # Sat, Sun skipped
        assert tc.business_days_between(fri, fri) == 0
        assert tc.business_days_between(fri, date(2026, 12, 25)) == 5

    def test_sniff_document(self):
        assert tc.sniff_document(b"%PDF-1.4", DepositError) == "application/pdf"
        assert tc.sniff_document(b"\xff\xd8\xff\xe0", DepositError) == "image/jpeg"
        for content, code in ((b"", "DOCUMENT_REQUIRED"), (b"<svg/>", "DOCUMENT_TYPE_NOT_ALLOWED"),
                              (b"%PDF-" + b"x" * tc.MAX_DOCUMENT_BYTES, "DOCUMENT_TOO_LARGE")):
            with pytest.raises(DepositError, match=code):
                tc.sniff_document(content, DepositError)

    def test_alert_once_is_deduplicated_by_the_database(self):
        conn = Conn([("treasury_alert_log", None)])
        assert run(tc.alert_once(conn, "deposit_overdue", "TESORO", TODAY)) is False
        assert "ON CONFLICT DO NOTHING" in conn.sql()[0]


# ====================================================================== access
class TestAccess:
    def test_scope(self):
        assert preparer().entity_filter() == "AYUNTAMIENTO"
        assert reconciler().entity_filter() is None
        with pytest.raises(DepositError, match="FORBIDDEN"):
            DepositAccess(A, False, False, False, "AYUNTAMIENTO").entity_filter()
        with pytest.raises(DepositError, match="FORBIDDEN"):
            DepositAccess(A, False, True, False, None).entity_filter()
        assert not preparer().can_read("TESORO")
        # an agent of the entity without treasury.prepare_deposit reads nothing
        assert not DepositAccess(A, False, False, False, "AYUNTAMIENTO").can_read("AYUNTAMIENTO")
        assert preparer().can_read("AYUNTAMIENTO")

    def test_allowed_actions_respect_four_eyes(self):
        d = deposit("in_transit")
        assert "confirm_manual" in D.allowed_actions(d, reconciler(B))
        assert "confirm_manual" not in D.allowed_actions(d, DepositAccess(A, True, True, True, None))
        assert "confirm_manual" not in D.allowed_actions(deposit(sent_by=C), DepositAccess(C, True, True, True, None))
        assert D.allowed_actions(deposit("prepared"), preparer())[:2] == ["send", "cancel"]
        assert "cancel" not in D.allowed_actions(deposit("confirmed"), reconciler())

    def test_detail_of_another_entity_is_not_found(self):
        conn = Conn([("FROM bank_deposits d", deposit(entity_code="TESORO"))])
        with pytest.raises(LookupError):
            run(D.detail(conn, uuid4(), preparer()))


# ====================================================================== create
def session_rows(*entities, status="booked", amount=500):
    return [{"id": uuid4(), "entity_code": e, "status": status, "amount": Decimal(amount)}
            for e in entities]


def account(mock=False, usable=True):
    return {"id": str(ACC), "entity_code": "AYUNTAMIENTO", "bank_code": "BANGE", "label": "x",
            "account_number": "MOCK-1" if mock else "000123456789", "is_mock": mock,
            "is_primary_collection": True}


def create_conn(rows, accounts=None, unique=False, carrier_ok=True):
    def many(q, a):
        if unique:
            raise asyncpg.UniqueViolationError("dup")
    return Conn([
        ("FROM cash_sessions cs WHERE cs.id = ANY", rows),
        ("WITH own AS", accounts if accounts is not None else [account()]),
        ("FROM users u JOIN agent_profiles", 1 if carrier_ok else None),
        ("INSERT INTO bank_deposits", uuid4()),
        ("INSERT INTO bank_deposit_sessions", many),
    ])


class TestCreate:
    def test_happy_path_locks_in_id_order_and_sums(self):
        rows = session_rows("AYUNTAMIENTO", "AYUNTAMIENTO")
        conn = create_conn(rows)
        out = run(D.create(conn, preparer(), session_ids=[r["id"] for r in rows],
                           destination_account_id=ACC))
        assert out["expected_amount"] == 1000 and out["sessions_count"] == 2
        assert out["reference"].startswith("DEP-20261222-AYUNTAMI-")
        q = next(s for s in conn.sql() if "FROM cash_sessions cs WHERE cs.id = ANY" in s)
        assert "ORDER BY cs.id FOR UPDATE" in q
        assert any("lock_timeout = '3s'" in s for s in conn.sql())
        assert any("bank_deposit_events" in s for s in conn.sql())

    @pytest.mark.parametrize("rows,code", [
        (session_rows("AYUNTAMIENTO", "TESORO"), "SESSIONS_OF_SEVERAL_ENTITIES"),
        (session_rows("TESORO"), "SESSION_NOT_FOUND"),
        (session_rows("AYUNTAMIENTO", status="counted"), "SESSION_NOT_BOOKED"),
        (session_rows("AYUNTAMIENTO", amount=0), "NOTHING_TO_DEPOSIT"),
    ])
    def test_refusals(self, rows, code):
        with pytest.raises(DepositError, match=code):
            run(D.create(create_conn(rows), preparer(), session_ids=[r["id"] for r in rows],
                         destination_account_id=ACC))

    def test_missing_session(self):
        rows = session_rows("AYUNTAMIENTO")
        with pytest.raises(DepositError, match="SESSION_NOT_FOUND"):
            run(D.create(create_conn(rows), preparer(), session_ids=[rows[0]["id"], uuid4()],
                         destination_account_id=ACC))

    def test_session_already_in_live_deposit(self):
        rows = session_rows("AYUNTAMIENTO")
        with pytest.raises(DepositError, match="SESSION_ALREADY_IN_DEPOSIT"):
            run(D.create(create_conn(rows, unique=True), preparer(), session_ids=[rows[0]["id"]],
                         destination_account_id=ACC))

    def test_account_must_be_a_destination_of_the_entity(self):
        rows = session_rows("AYUNTAMIENTO")
        with pytest.raises(DepositError, match="INVALID_DESTINATION_ACCOUNT"):
            run(D.create(create_conn(rows), preparer(), session_ids=[rows[0]["id"]],
                         destination_account_id=uuid4()))

    def test_mock_account_refused_in_production(self, monkeypatch):
        monkeypatch.setattr(tc, "is_production", lambda: True)
        rows = session_rows("AYUNTAMIENTO")
        with pytest.raises(DepositError, match="MOCK_ACCOUNT_IN_PRODUCTION"):
            run(D.create(create_conn(rows, accounts=[account(mock=True)]), preparer(),
                         session_ids=[rows[0]["id"]], destination_account_id=ACC))

    def test_carrier_must_belong_to_the_entity(self):
        rows = session_rows("AYUNTAMIENTO")
        with pytest.raises(DepositError, match="INVALID_CARRIER"):
            run(D.create(create_conn(rows, carrier_ok=False), preparer(), session_ids=[rows[0]["id"]],
                         destination_account_id=ACC, carried_by=C))

    def test_requires_prepare_permission(self):
        with pytest.raises(DepositError, match="FORBIDDEN"):
            run(D.create(Conn(), reconciler(), session_ids=[uuid4()], destination_account_id=ACC))

    def test_destination_falls_back_to_tesoro(self):
        conn = Conn([("WITH own AS", [account()])])
        out = run(D.destination_accounts(conn, "MIN_X"))
        assert "ELSE 'TESORO'" in conn.sql()[0]
        assert out[0]["account_masked"].endswith("6789") and "account_number" not in out[0]


# ====================================================================== transitions
def send_conn(d, *, fail_update=False):
    def upd(q, a):
        if fail_update:
            raise RuntimeError("db down")
    return Conn([
        ("prepared_on", d),
        ("FOR UPDATE", d),
        ("UPDATE bank_deposits", upd),
        ("SELECT destination_account_id FROM bank_deposits", None),
    ])


class TestSend:
    def test_send_uploads_then_moves_in_transit(self, no_side_effects):
        d = deposit("prepared")
        out = run(D.send(send_conn(d), d["id"], preparer(), slip_number="BRD-1", slip_date=TODAY,
                         slip=b"%PDF-1.4", slip_filename="s.pdf"))
        assert out["status"] == "in_transit" and not out["matched"]
        assert no_side_effects["uploads"] == [("deposit-slip", "application/pdf")]

    def test_failed_transition_deletes_the_uploaded_slip(self, no_side_effects):
        d = deposit("prepared")
        with pytest.raises(RuntimeError):
            run(D.send(send_conn(d, fail_update=True), d["id"], preparer(), slip_number="BRD-1",
                       slip_date=TODAY, slip=b"%PDF-1.4", slip_filename="s.pdf"))
        assert len(no_side_effects["deletes"]) == 1

    @pytest.mark.parametrize("slip_date", [TODAY + timedelta(days=1), TODAY - timedelta(days=3)])
    def test_slip_date_bounds(self, slip_date, no_side_effects):
        d = deposit("prepared")
        with pytest.raises(DepositError, match="INVALID_SLIP_DATE"):
            run(D.send(send_conn(d), d["id"], preparer(), slip_number="BRD-1", slip_date=slip_date,
                       slip=b"%PDF-1.4", slip_filename="s.pdf"))
        assert no_side_effects["uploads"] == []

    def test_send_other_entity_or_wrong_status(self):
        d = deposit("prepared", entity_code="TESORO")
        with pytest.raises(LookupError):
            run(D.send(send_conn(d), d["id"], preparer(), slip_number="BRD-1", slip_date=TODAY,
                       slip=b"%PDF-1.4", slip_filename="s.pdf"))
        d = deposit("in_transit")
        with pytest.raises(DepositError, match="INVALID_STATUS"):
            run(D.send(send_conn(d), d["id"], preparer(), slip_number="BRD-1", slip_date=TODAY,
                       slip=b"%PDF-1.4", slip_filename="s.pdf"))


class TestConfirmation:
    def test_same_amount_confirms_and_marks_payments_deposited(self):
        d = deposit()
        conn = Conn([("FOR UPDATE", d)])
        out = run(D.confirm_manual(conn, d["id"], reconciler(), amount=Decimal("1000"),
                                   note="Avis de crédit reçu"))
        assert out["status"] == "confirmed"
        upd = next(s for s in conn.sql("exec") if "UPDATE service_payments" in s)
        assert "accounting_status = 'deposited'" in upd and "csp.entry_type = 'collection'" in upd
        assert "sp.accounting_status = 'booked'" in upd

    def test_other_amount_is_a_discrepancy_and_alerts(self, no_side_effects):
        d = deposit()
        conn = Conn([("FOR UPDATE", d), ("FROM users u", [{"id": C, "email": "x"}])])
        out = run(D.confirm_manual(conn, d["id"], reconciler(), amount=Decimal("900"),
                                   note="Avis de crédit reçu"))
        assert out["status"] == "discrepancy"
        assert not any("UPDATE service_payments" in s for s in conn.sql())
        assert no_side_effects["sent"][0][1]["confirmed"] == "900"

    @pytest.mark.parametrize("who", [A, C, B])
    def test_four_eyes(self, who):
        # preparer A, carrier C, sender B: none of them confirms
        d = deposit(carried_by=C, sent_by=B)
        with pytest.raises(DepositError, match="FOUR_EYES"):
            run(D.confirm_manual(Conn([("FOR UPDATE", d)]), d["id"], reconciler(who),
                                 amount=Decimal(1000), note="Avis de crédit reçu"))

    def test_note_required(self):
        with pytest.raises(DepositError, match="JUSTIFICATION_REQUIRED"):
            run(D.confirm_manual(Conn(), uuid4(), reconciler(), amount=Decimal(1), note="ok"))

    def test_resolve_discrepancy(self):
        d = deposit("discrepancy", confirmed_amount=Decimal(900))
        conn = Conn([("FOR UPDATE", d)])
        assert run(D.resolve(conn, d["id"], reconciler(), "Écart accepté, frais bancaires"))["status"] == "confirmed"
        assert any("UPDATE service_payments" in s for s in conn.sql())
        for who in (A, C):  # preparer and sender
            sent = deposit("discrepancy", confirmed_amount=Decimal(900), sent_by=C)
            with pytest.raises(DepositError, match="FOUR_EYES"):
                run(D.resolve(Conn([("FOR UPDATE", sent)]), sent["id"], reconciler(who), "Écart accepté, frais"))
        with pytest.raises(DepositError, match="INVALID_STATUS"):
            run(D.resolve(Conn([("FOR UPDATE", deposit())]), d["id"], reconciler(), "Écart accepté, frais"))

    def test_cancel_releases_sessions(self):
        d = deposit("in_transit")
        conn = Conn([("FOR UPDATE", d)])
        assert run(D.cancel(conn, d["id"], preparer(), "Erreur de sélection"))["status"] == "cancelled"
        assert any("line_status = 'released'" in s for s in conn.sql())
        with pytest.raises(DepositError, match="INVALID_STATUS"):
            run(D.cancel(Conn([("FOR UPDATE", deposit("confirmed"))]), d["id"], preparer(), "Erreur de sélection"))
        with pytest.raises(DepositError, match="REASON_REQUIRED"):
            run(D.cancel(Conn(), d["id"], preparer(), "non"))


class TestJobs:
    def test_overdue_excludes_historical_and_counts_business_days(self, no_side_effects):
        rows = [{"entity_code": "AYUNTAMIENTO", "booked_on": date(2026, 12, 16), "amount": Decimal(10)},
                {"entity_code": "TESORO", "booked_on": date(2026, 12, 21), "amount": Decimal(10)}]
        conn = Conn([("system_rules", 2), ("FROM cash_sessions cs", rows),
                     ("treasury_alert_log", 1), ("FROM users u", [{"id": C}])])
        assert run(D.overdue_alerts(conn, TODAY)) == 1
        q = next(s for s in conn.sql() if "FROM cash_sessions cs" in s)
        assert "NOT cs.is_historical" in q
        assert [m["entity"] for _, m in no_side_effects["sent"]] == ["AYUNTAMIENTO"]

    def test_alerts_sent_once_a_day(self, no_side_effects):
        rows = [{"entity_code": "AYUNTAMIENTO", "booked_on": date(2026, 12, 10), "amount": Decimal(10)}]
        conn = Conn([("FROM cash_sessions cs", rows), ("treasury_alert_log", None)])
        assert run(D.overdue_alerts(conn, TODAY)) == 0 and no_side_effects["sent"] == []

    def test_backlog_digest(self, no_side_effects):
        conn = Conn([("FROM bank_statement_lines", 3), ("FROM bank_deposits", 1),
                     ("treasury_alert_log", 1), ("FROM users u", [{"id": C}, {"id": B}])])
        assert run(R.backlog_alert(conn, TODAY)) == 2
        assert no_side_effects["sent"][0][1] == {"lines": 3, "deposits": 1, "days": 7}


# ====================================================================== reconciliation
def line(amount, **kw):
    ln = {"id": uuid4(), "account_id": ACC, "amount": Decimal(amount), "value_date": TODAY,
          "bank_reference": "BR-1", "customer_reference": None, "description": "DEPOSITO BRD-777",
          "match_status": "unmatched", "bank_code": "BANGE", "account_entity": "TESORO"}
    ln.update(kw)
    return ln


def cands(deposit=(), gateway=(), reversement=()):
    return {"deposit": list(deposit), "gateway": list(gateway), "reversement": list(reversement)}


class TestPick:
    def test_gateway_needs_reference_and_amount(self):
        g = {"id": "g1", "bank_reference": "BR-1", "amount": 1000.0}
        assert R._pick(line(1000), cands(gateway=[g])) == ("gateway", "g1")
        assert R._pick(line(999), cands(gateway=[g])) is None

    def test_single_deposit_with_same_amount(self):
        d = {"id": "d1", "expected_amount": 1000.0, "slip_number": "BRD-9"}
        assert R._pick(line(1000), cands(deposit=[d])) == ("deposit", "d1")

    def test_slip_number_disambiguates(self):
        d1 = {"id": "d1", "expected_amount": 1000.0, "slip_number": "BRD-777"}
        d2 = {"id": "d2", "expected_amount": 1000.0, "slip_number": "BRD-888"}
        assert R._pick(line(1000), cands(deposit=[d1, d2])) == ("deposit", "d1")
        assert R._pick(line(1000, description="DEPOSITO"), cands(deposit=[d1, d2])) is None

    def test_other_slip_number_in_text_is_never_overridden(self):
        d = {"id": "d1", "expected_amount": 1000.0, "slip_number": "BRD-9"}
        other = {"id": "d2", "expected_amount": 1000.0, "slip_number": "BRD-777"}
        assert R._pick(line(1000), cands(deposit=[d, other])) == ("deposit", "d2")

    def test_reversement_by_reference_or_unique_same_day(self):
        r1 = {"id": "r1", "total_amount": 500.0, "transfer_reference": "VIR-1", "value_date": TODAY.isoformat()}
        r2 = {"id": "r2", "total_amount": 500.0, "transfer_reference": "VIR-2", "value_date": TODAY.isoformat()}
        assert R._pick(line(-500, description="VIR-2 AYTO"), cands(reversement=[r1, r2])) == ("reversement", "r2")
        assert R._pick(line(-500, description="TRANSFER"), cands(reversement=[r1, r2])) is None
        assert R._pick(line(-500, description="TRANSFER"), cands(reversement=[r1])) == ("reversement", "r1")


class TestAccounts:
    rows = [{"id": uuid4(), "entity_code": "TESORO", "bank_code": "BANGE", "account_number": "00012345678",
             "iban": None, "is_mock": False, "is_active": True},
            {"id": uuid4(), "entity_code": "AYUNTAMIENTO", "bank_code": "BGFI", "account_number": "MOCK-AYTO-1",
             "iban": None, "is_mock": True, "is_active": True}]

    def test_exact_and_prefixed_number(self):
        conn = Conn([("FROM entity_bank_accounts", self.rows)])
        assert run(R._account_for(conn, "000-123-45678"))["bank_code"] == "BANGE"
        assert run(R._account_for(conn, "BANGGQGQ/00012345678"))["bank_code"] == "BANGE"
        with pytest.raises(ReconciliationError, match="ACCOUNT_UNKNOWN"):
            run(R._account_for(conn, "999"))

    def test_mock_refused_in_production(self, monkeypatch):
        monkeypatch.setattr(tc, "is_production", lambda: True)
        with pytest.raises(ReconciliationError, match="MOCK_ACCOUNT_IN_PRODUCTION"):
            run(R._account_for(Conn([("FROM entity_bank_accounts", self.rows)]), "MOCK-AYTO-1"))

    def test_ambiguous(self):
        rows = [dict(self.rows[0]), dict(self.rows[0], id=uuid4())]
        with pytest.raises(ReconciliationError, match="ACCOUNT_AMBIGUOUS"):
            run(R._account_for(Conn([("FROM entity_bank_accounts", rows)]), "00012345678"))


MT940 = (":20:STMT-1\r\n:25:00012345678\r\n:28C:1/1\r\n:60F:C261222XAF0,00\r\n"
         ":61:261222C1000,00NTRFNONREF//BR-1\r\n:86:DEPOSITO BRD-777\r\n"
         ":62F:C261222XAF1000,00\r\n-").encode()

IMPORTER = ReconciliationAccess(A, True, True, True)


def import_conn(**over):
    rules = [("FROM entity_bank_accounts WHERE is_active", TestAccounts.rows),
             ("SELECT 1 FROM bank_statements WHERE file_sha256", over.get("already")),
             ("SELECT closing_balance FROM bank_statements", None),
             ("INSERT INTO bank_statements", over.get("insert", uuid4())),
             ("SELECT id FROM bank_statement_lines", [])]
    return Conn(rules)


class TestImport:
    def test_import_stores_statement_lines_and_file(self, no_side_effects):
        conn = import_conn()
        out = run(R.import_file(conn, IMPORTER, content=MT940, filename="st.sta"))
        assert out["lines"] == 1 and out["statements"][0]["bank_code"] == "BANGE"
        assert no_side_effects["uploads"] == [("bank-statement", "text/plain")]
        many = next(c for c in conn.calls if c[0] == "many")
        assert many[2][0][0][5] == Decimal("1000.00")

    @pytest.mark.parametrize("content,code", [
        (b"", "EMPTY"), (b"x" * (5 * 1024 * 1024 + 1), "FILE_TOO_LARGE"),
        (b"hello", "STATEMENT_UNKNOWN_FORMAT"),
        (MT940.replace(b":62F:C261222XAF1000", b":62F:C261222XAF9000"), "STATEMENT_BALANCE_MISMATCH"),
        (MT940.replace(b"XAF", b"EUR"), "CURRENCY_NOT_SUPPORTED"),
    ])
    def test_refusals_before_any_upload(self, content, code, no_side_effects):
        with pytest.raises(ReconciliationError, match=code):
            run(R.import_file(import_conn(), IMPORTER, content=content, filename="st.sta"))
        assert no_side_effects["uploads"] == []

    def test_same_file_refused(self, no_side_effects):
        with pytest.raises(ReconciliationError, match="STATEMENT_ALREADY_IMPORTED"):
            run(R.import_file(import_conn(already=1), IMPORTER, content=MT940, filename="st.sta"))

    def test_movement_already_imported_deletes_the_file(self, no_side_effects):
        err = asyncpg.UniqueViolationError("dup")
        err.constraint_name = "uq_bsl_movement"
        with pytest.raises(ReconciliationError, match="LINES_ALREADY_IMPORTED"):
            run(R.import_file(import_conn(insert=err), IMPORTER, content=MT940, filename="st.sta"))
        assert len(no_side_effects["deletes"]) == 1

    def test_requires_import_permission(self):
        with pytest.raises(ReconciliationError, match="FORBIDDEN"):
            run(R.import_file(Conn(), ReconciliationAccess(A, True, True, False), content=MT940,
                              filename="st.sta"))


RECO = ReconciliationAccess(B, True, True, False)


class TestManualQueue:
    def test_match_deposit_applies_bank_amount(self):
        ln = line(1000)
        d = deposit()
        conn = Conn([("FOR UPDATE OF l", ln), ("d.status = 'in_transit' AND d.destination_account_id",
                     [{"id": str(d["id"]), "expected_amount": 1000.0, "slip_number": "BRD-777"}]),
                     ("FROM bank_deposits WHERE id = $1 FOR UPDATE", d)])
        out = run(R.match(conn, ln["id"], RECO, match_type="deposit", target_id=d["id"],
                          note="Crédit identifié"))
        assert out["deposit_status"] == "confirmed"
        assert any("UPDATE service_payments" in s for s in conn.sql())

    def test_target_must_be_a_candidate(self):
        conn = Conn([("FOR UPDATE OF l", line(1000))])
        with pytest.raises(ReconciliationError, match="INVALID_TARGET"):
            run(R.match(conn, uuid4(), RECO, match_type="deposit", target_id=uuid4(), note="Crédit identifié"))

    def test_gateway_amount_must_match(self):
        g = uuid4()
        conn = Conn([("FOR UPDATE OF l", line(1000)),
                     ("FROM bank_transactions bt", [{"id": str(g), "bank_reference": "X", "amount": 990.0}])])
        with pytest.raises(ReconciliationError, match="AMOUNT_MISMATCH"):
            run(R.match(conn, uuid4(), RECO, match_type="gateway", target_id=g, note="Crédit identifié"))

    def test_matched_line_is_never_unmatched(self):
        conn = Conn([("FOR UPDATE OF l", line(1000, match_status="matched"))])
        with pytest.raises(ReconciliationError, match="LINE_NOT_UNMATCHED"):
            run(R.match(conn, uuid4(), RECO, match_type="deposit", target_id=uuid4(), note="Crédit identifié"))
        with pytest.raises(ReconciliationError, match="LINE_NOT_UNMATCHED"):
            run(R.set_status(conn, uuid4(), RECO, status="ignored", note="Frais bancaires"))
        out = run(R.set_status(conn, uuid4(), RECO, status="disputed", note="Montant contesté"))
        assert out["match_status"] == "disputed"

    def test_target_raced_by_another_line(self):
        d = deposit()
        conn = Conn([("FOR UPDATE OF l", line(1000)),
                     ("d.status = 'in_transit' AND d.destination_account_id",
                      [{"id": str(d["id"]), "expected_amount": 1000.0, "slip_number": None}]),
                     ("UPDATE bank_statement_lines", asyncpg.UniqueViolationError("dup"))])
        with pytest.raises(ReconciliationError, match="TARGET_ALREADY_MATCHED"):
            run(R.match(conn, uuid4(), RECO, match_type="deposit", target_id=d["id"], note="Crédit identifié"))

    def test_requires_reconcile_and_justification(self):
        with pytest.raises(ReconciliationError, match="FORBIDDEN"):
            run(R.set_status(Conn(), uuid4(), ReconciliationAccess(A, True, False, True),
                             status="ignored", note="Frais bancaires"))
        with pytest.raises(ReconciliationError, match="JUSTIFICATION_REQUIRED"):
            run(R.set_status(Conn(), uuid4(), RECO, status="ignored", note="frais"))

    def test_auto_match_skips_raced_lines(self):
        conn = Conn([("FOR UPDATE OF l", line(1000)),
                     ("d.status = 'in_transit' AND d.destination_account_id",
                      [{"id": str(uuid4()), "expected_amount": 1000.0, "slip_number": None}]),
                     ("UPDATE bank_statement_lines", asyncpg.UniqueViolationError("dup"))])
        assert run(R._auto_one(conn, uuid4())) is False
        assert any("UPDATE bank_statement_lines" in q for q in conn.sql("exec"))  # it did try

    def test_list_lines_escapes_like(self):
        conn = Conn([("SELECT COUNT(*)", 0)])
        run(R.list_lines(conn, q="50%_x"))
        assert conn.calls[0][2][3] == "%50\\%\\_x%"
        with pytest.raises(ReconciliationError, match="INVALID_DIRECTION"):
            run(R.list_lines(Conn(), direction="both"))


# ====================================================================== wiring
class TestWiring:
    def test_routes_registered_with_permissions(self):
        from app.modules.payments.api.bank_routes import _http, router
        paths = {(r.path, tuple(sorted(r.methods))) for r in router.routes}
        for p, m in [("/treasury/bank/deposits", "POST"),
                     ("/treasury/bank/deposits/{deposit_id}/send", "POST"),
                     ("/treasury/bank/deposits/{deposit_id}/confirm", "POST"),
                     ("/treasury/bank/deposits/{deposit_id}/resolve", "POST"),
                     ("/treasury/bank/deposits/{deposit_id}/slip-pdf", "GET"),
                     ("/treasury/bank/deposits/carriers", "GET"),
                     ("/treasury/bank/statements/import", "POST"),
                     ("/treasury/bank/statement-lines/{line_id}/match", "POST")]:
            assert (p, (m,)) in paths
        src = _src("modules/payments/api/bank_routes.py")
        assert src.count('permission_required("treasury.prepare_deposit")') == 3
        assert src.count('permission_required("treasury.import_statement")') == 1
        assert src.count('permission_required("treasury.reconcile")') == 9
        assert src.count('extra="forbid"') == 5
        assert '"Cache-Control": "no-store"' in src
        assert "bank_routes import router as bank_router" in _src("main.py")
        assert _http(LookupError("DEPOSIT_NOT_FOUND")).status_code == 404
        assert _http(DepositError("FOUR_EYES")).status_code == 409
        assert _http(ReconciliationError("NEW")).status_code == 422

    def test_events_notifications_scheduler(self):
        from app.core.events import EventType
        from app.modules.communications.handlers import notification_handler as nh
        for ev, tpl in (("DEPOSIT_OVERDUE", "deposit_overdue"),
                        ("DEPOSIT_DISCREPANCY", "deposit_discrepancy"),
                        ("RECONCILIATION_BACKLOG", "reconciliation_backlog")):
            cfg = nh.EVENT_NOTIFICATION_MAP[getattr(EventType, ev)]
            assert cfg.template_code == tpl and not cfg.requires_user_prefs
            assert f'"{tpl}": "{ev}"' in _src("modules/communications/handlers/notification_handler.py")
        sched = _src("core/scheduler.py")
        assert '"bank-reconciliation-daily"' in sched
        assert "pg_try_advisory_lock(hashtext('bank-reconciliation-daily'))" in sched

    def test_analyst_tool_scoped(self):
        from app.modules.shared.services.analyst_scope import AnalystScope, ScopeDenied
        from app.modules.shared.services.supervisor_collection_tools import COLLECTION_FUNCTION_MAP
        fn = COLLECTION_FUNCTION_MAP["get_bank_reconciliation_status"]
        with pytest.raises(ScopeDenied):
            run(fn(Conn()))
        conn = Conn()
        out = run(fn(conn, _scope=AnalystScope(user_id="u", is_admin=False, entity_codes=("AYUNTAMIENTO",))))
        assert all(c[2][0] == ["AYUNTAMIENTO"] for c in conn.calls)
        assert "d.entity_code = ANY($1::text[])" in conn.sql()[0]
        assert "a.entity_code = ANY($1::text[])" in conn.sql()[2]
        assert out["sessions_to_deposit"] == 0


class TestCarriers:
    def test_carriers_mirror_the_create_check(self):
        conn = Conn([("FROM users u", [{"id": C, "full_name": "Agent C"}])])
        out = run(D.carriers(conn, "AYUNTAMIENTO"))
        assert out == [{"id": str(C), "full_name": "Agent C"}]
        q = conn.sql("fetch")[0]
        # same eligibility as create's INVALID_CARRIER check
        for frag in ("ap.is_active", "u.status = 'active'", "e.code = $1"):
            assert frag in q
        assert conn.calls[0][2] == ("AYUNTAMIENTO",)

    def test_route_refuses_foreign_entity(self, monkeypatch):
        from fastapi import HTTPException
        from app.modules.payments.api import bank_routes as br

        async def fake_access(db, uid):
            return preparer()
        monkeypatch.setattr(br, "resolve_deposit_access", fake_access)
        user = type("U", (), {"id": A})()
        with pytest.raises(HTTPException) as e:
            run(br.deposit_carriers(entity="CAMARA_COMERCIO", current_user=user, db=Conn(), _=None))
        assert e.value.status_code == 404
        conn = Conn([("FROM users u", [])])
        assert run(br.deposit_carriers(entity="AYUNTAMIENTO", current_user=user, db=conn, _=None)) == {"items": []}


class TestStatementFourEyes:
    """A deposit is never confirmed by the people who handled the cash: not by
    their own manual match, nor through a statement they imported."""

    STMT = uuid4()

    def _conn(self, d, importer):
        return Conn([("FROM bank_deposits WHERE id = $1 FOR UPDATE", d),
                     ("SELECT imported_by FROM bank_statements", importer)])

    def _line(self):
        return {"id": uuid4(), "account_id": ACC, "amount": Decimal("1000"), "statement_id": self.STMT}

    def _applied(self, monkeypatch):
        seen = []

        async def fake(conn, d, **kw):
            seen.append(kw)
            return "confirmed"
        monkeypatch.setattr(D, "apply_bank_amount", fake)
        return seen

    @pytest.mark.parametrize("who", ["prepared_by", "carried_by", "sent_by"])
    def test_manual_match_by_a_cash_handler_is_refused(self, monkeypatch, who):
        seen = self._applied(monkeypatch)
        d = deposit(prepared_by=A, carried_by=C, sent_by=B)
        with pytest.raises(DepositError, match="FOUR_EYES"):
            run(R._apply(self._conn(d, uuid4()), self._line(), "deposit", d["id"], d[who], "note longue"))
        assert seen == []

    @pytest.mark.parametrize("who", ["prepared_by", "carried_by", "sent_by"])
    def test_auto_match_from_a_handler_imported_statement_is_refused(self, monkeypatch, who):
        seen = self._applied(monkeypatch)
        d = deposit(prepared_by=A, carried_by=C, sent_by=B)
        conn = self._conn(d, d[who])
        with pytest.raises(DepositError, match="FOUR_EYES"):
            run(R._apply(conn, self._line(), "deposit", d["id"], None, None))
        assert seen == []
        assert conn.calls[-1][2] == (self.STMT,)

    def test_third_party_import_and_match_confirm(self, monkeypatch):
        seen = self._applied(monkeypatch)
        d = deposit(prepared_by=A, carried_by=A, sent_by=A)
        assert run(R._apply(self._conn(d, B), self._line(), "deposit", d["id"], None, None)) == "confirmed"
        assert run(R._apply(self._conn(d, A), self._line(), "deposit", d["id"], C, "tiers valide")) == "confirmed"
        assert len(seen) == 2

    def test_auto_one_leaves_the_line_in_the_queue(self, monkeypatch):
        self._applied(monkeypatch)
        d = deposit(prepared_by=A, carried_by=A, sent_by=A)
        line = dict(self._line(), match_status="unmatched", bank_code="BANGE", account_entity="AYUNTAMIENTO")
        monkeypatch.setattr(R, "_pick", staticmethod(lambda l, c: ("deposit", str(d["id"]))))

        async def cands(conn, l):
            return {}
        monkeypatch.setattr(R, "_candidates", staticmethod(cands))
        conn = Conn([("FOR UPDATE OF l", line)] + self._conn(d, A).rules)
        assert run(R._auto_one(conn, line["id"])) is False
        assert conn.rollbacks == 1


class TestMatchDepositIsBounded:
    def test_only_same_amount_credits_in_window(self):
        d = {"destination_account_id": ACC, "expected_amount": Decimal(1000), "slip_date": TODAY}
        conn = Conn([("FROM bank_deposits WHERE id = $1 AND status = 'in_transit'", d),
                     ("SELECT id FROM bank_statement_lines", [])])
        assert run(R.match_deposit(conn, uuid4())) is False
        q = next(c for c in conn.calls if "SELECT id FROM bank_statement_lines" in c[1])
        assert "amount = $2" in q[1] and "LIMIT 20" in q[1]
        assert q[2][:3] == (ACC, Decimal(1000), TODAY)

    def test_not_in_transit_does_nothing(self):
        conn = Conn()
        assert run(R.match_deposit(conn, uuid4())) is False
        assert len(conn.calls) == 1
