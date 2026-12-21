"""
Phase L — guichet unique (L2) and instalment plans (L3), migration 347.

L2: a licence used to be paid with one service_payment PER collecting entity
(TESORO / AYUNTAMIENTO / CAMARA_COMERCIO). Now ONE payment at the collector
(fiscal_config_rules 'payment_collection', TESORO by default) split by
beneficiary in payment_allocations; obligations become 'paid' only when
fully covered (license_obligations.amount_paid).
L3: instalment plans from service_bundles config — equal XAF tranches,
last due date within the licence deadline, tranches paid in order and
split pro rata over the plan obligations.
"""

import asyncio
import contextlib
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest

from app.modules.fiscal_services.models.config_rules import ConfigRuleCreate, ConfigType
from app.modules.fiscal_services.services import licence_payment_service as lps
from app.modules.fiscal_services.services import license_service as ls_mod
from app.modules.fiscal_services.services.licence_payment_service import (
    LicencePaymentService,
    add_months,
    due_date_at,
    installment_schedule,
    max_installments_fitting,
    prorata,
    remaining_due,
    split_equal,
    split_principal_penalty,
)
from app.modules.fiscal_services.services.license_service import LicenseService
from app.modules.payments.services import payment_allocation_service as pas

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"
MIGRATION = BACKEND / "database" / "migrations" / "347_licence_single_payment_installments.sql"

D = Decimal


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


def run(coro):
    return asyncio.run(coro)


class FakeConn:
    """asyncpg stand-in routing by SQL substring; records every statement."""

    def __init__(self, rows=None, vals=None, fetches=None):
        self.rows = rows or {}
        self.vals = vals or {}
        self.fetches = fetches or {}
        self.sql = []

    @contextlib.asynccontextmanager
    async def _tx(self):
        yield self

    def transaction(self, **_kw):
        return self._tx()

    @staticmethod
    def _match(table, sql, args):
        for key, value in table.items():
            if key in sql:
                return value(sql, args) if callable(value) else value
        return None

    async def fetchrow(self, sql, *args):
        self.sql.append((sql, args))
        return self._match(self.rows, sql, args)

    async def fetchval(self, sql, *args):
        self.sql.append((sql, args))
        return self._match(self.vals, sql, args)

    async def fetch(self, sql, *args):
        self.sql.append((sql, args))
        return self._match(self.fetches, sql, args) or []

    async def execute(self, sql, *args):
        self.sql.append((sql, args))
        return "OK"

    def index(self, needle: str) -> int:
        return next(i for i, (s, _a) in enumerate(self.sql) if needle in s)


ROUTING = [
    {"validates_fee_type": "tesoro", "entity_code": "TESORO"},
    {"validates_fee_type": "municipal", "entity_code": "AYUNTAMIENTO"},
    {"validates_fee_type": "chamber", "entity_code": "CAMARA_COMERCIO"},
]


# ======================================================== pure: splitting

def test_split_equal_xaf_integers_last_takes_remainder():
    assert split_equal(D("5000001"), 4) == [D("1250000")] * 3 + [D("1250001")]
    parts = split_equal(D("100000.50"), 3)
    assert parts[:2] == [D("33333"), D("33333")]
    assert sum(parts) == D("100000.50")


@pytest.mark.parametrize("total,n", [(D("1"), 2), (D("7"), 3), (D("999999"), 12), (D("10000"), 2)])
def test_split_equal_is_exact(total, n):
    parts = split_equal(total, n)
    assert len(parts) == n and sum(parts) == total
    assert all(p == p.to_integral_value() for p in parts[:-1])


def test_prorata_exact_capped_and_remainder_to_largest():
    owed = {"a": D("100000"), "b": D("50000"), "c": D("25000")}
    out = prorata(D("100001"), owed)
    assert sum(out.values()) == D("100001")
    assert all(out[k] <= owed[k] for k in out)
    # floor shares 57143 / 28571 / 14285 → remainder 2 to the largest debtor
    assert out["a"] == D("57145")


def test_prorata_full_amount_returns_everything_owed():
    owed = {"a": D("10"), "b": D("0"), "c": D("5")}
    assert prorata(D("15"), owed) == {"a": D("10"), "c": D("5")}


def test_prorata_refuses_more_than_owed():
    with pytest.raises(ValueError, match="INSTALLMENT_EXCEEDS_REMAINING"):
        prorata(D("16"), {"a": D("10"), "b": D("5")})


def test_prorata_never_exceeds_a_small_debt():
    owed = {"big": D("1000000"), "tiny": D("1")}
    out = prorata(D("999999"), owed)
    assert out.get("tiny", D("0")) <= 1 and sum(out.values()) == D("999999")


def test_principal_is_covered_before_penalty():
    ob = {"amount": D("1000"), "penalty_amount": D("100"), "amount_paid": D("900")}
    assert remaining_due(ob) == D("200")
    assert split_principal_penalty(ob, D("200")) == (D("100"), D("100"))
    assert split_principal_penalty(ob, D("50")) == (D("50"), D("0"))


# ======================================================== pure: schedule

def test_add_months_clamps_day():
    assert add_months(date(2027, 1, 31), 1) == date(2027, 2, 28)
    assert add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
    assert add_months(date(2027, 11, 15), 3) == date(2028, 2, 15)


def test_due_dates_per_frequency():
    s = date(2027, 1, 10)
    assert installment_schedule(s, "monthly", 3) == [date(2027, 1, 10), date(2027, 2, 10), date(2027, 3, 10)]
    assert due_date_at(s, "weekly", 2) == date(2027, 1, 24)
    assert due_date_at(s, "biweekly", 1) == date(2027, 1, 24)
    assert due_date_at(s, "quarterly", 1) == date(2027, 4, 10)
    with pytest.raises(ValueError, match="INSTALLMENT_FREQUENCY_UNSUPPORTED"):
        due_date_at(s, "daily", 1)


@pytest.mark.parametrize("start,expected", [
    (date(2027, 1, 15), 4),   # 15/01, 15/02, 15/03, 15/04 ≤ 30/04
    (date(2027, 2, 15), 3),
    (date(2027, 4, 30), 1),   # only today fits
    (date(2027, 5, 1), 0),    # deadline passed
])
def test_max_installments_fitting_deadline(start, expected):
    assert max_installments_fitting(start, "monthly", date(2027, 4, 30), 4) == expected


def test_max_installments_capped_at_twelve():
    assert max_installments_fitting(date(2027, 1, 1), "weekly", None, 52) == 12


def _lic(**kw):
    base = {"id": uuid4(), "status": "open", "deadline": date(2027, 4, 30),
            "fiscal_year": 2027, "company_id": uuid4(), "bundle_id": uuid4(),
            "zone_id": uuid4(), "city_id": uuid4(), "processing_mode": None}
    base.update(kw)
    return base


BUNDLE = {"installment_eligible": True, "max_installments": 4,
          "installment_frequency": "monthly", "deadline_month": 4, "deadline_day": 30}


def test_eligibility_rules():
    e = LicencePaymentService._eligibility(_lic(), BUNDLE, D("400000"), date(2027, 2, 15))
    assert e["eligible"] and e["allowed_counts"] == [2, 3] and e["max_installments"] == 3
    e = LicencePaymentService._eligibility(_lic(), {**BUNDLE, "installment_eligible": False}, D("1"), date(2027, 1, 1))
    assert e["reason"] == "INSTALLMENTS_NOT_ELIGIBLE"
    e = LicencePaymentService._eligibility(_lic(), BUNDLE, D("400000"), date(2027, 4, 20))
    assert e["reason"] == "INSTALLMENT_WINDOW_EXCEEDED" and e["max_installments"] == 1
    e = LicencePaymentService._eligibility(_lic(status="paid"), BUNDLE, D("1"), date(2027, 1, 1))
    assert e["reason"] == "LICENSE_NOT_PAYABLE"
    e = LicencePaymentService._eligibility(_lic(), {**BUNDLE, "installment_frequency": "daily"}, D("9"), date(2027, 1, 1))
    assert e["reason"] == "INSTALLMENT_FREQUENCY_UNSUPPORTED"


def test_deadline_falls_back_to_bundle_config():
    assert LicencePaymentService._deadline(_lic(deadline=None), BUNDLE) == date(2027, 4, 30)


# ======================================================== config / collector

def test_payment_collection_config_type_validated():
    assert ConfigType.payment_collection.value == "payment_collection"
    ConfigRuleCreate(config_type="payment_collection", config={"collector_entity_code": "TESORO"})
    with pytest.raises(ValueError):
        ConfigRuleCreate(config_type="payment_collection", config={})
    with pytest.raises(ValueError):
        ConfigRuleCreate(config_type="payment_collection",
                         config={"collector_entity_code": "TESORO", "installment_grace_days": 500})


def test_collector_defaults_and_falls_back_to_tesoro():
    conn = FakeConn(rows={"payment_collection": None}, fetches={"v_obligation_routing": ROUTING})
    assert run(LicencePaymentService.collector(conn)) == ("TESORO", "tesoro")
    conn = FakeConn(rows={"payment_collection": {"config": '{"collector_entity_code": "AYUNTAMIENTO"}'}},
                    fetches={"v_obligation_routing": ROUTING})
    assert run(LicencePaymentService.collector(conn)) == ("AYUNTAMIENTO", "municipal")
    conn = FakeConn(rows={"payment_collection": {"config": {"collector_entity_code": "MIN_TURISMO"}}},
                    fetches={"v_obligation_routing": ROUTING})
    assert run(LicencePaymentService.collector(conn)) == ("TESORO", "tesoro")


def test_build_lines_beneficiary_from_routing():
    conn = FakeConn(fetches={"v_obligation_routing": ROUTING})
    obls = [
        {"id": 1, "fee_type": "municipal", "amount": D("100"), "penalty_amount": D("10"), "amount_paid": D("0")},
        {"id": 2, "fee_type": "chamber", "amount": D("50"), "penalty_amount": D("0"), "amount_paid": D("0")},
        {"id": 3, "fee_type": "unknown", "amount": D("5"), "penalty_amount": D("0"), "amount_paid": D("0")},
    ]
    lines = run(LicencePaymentService.build_lines(conn, obls, {1: D("110"), 2: D("50"), 3: D("5")}))
    assert [ln["beneficiary_entity_code"] for ln in lines] == ["AYUNTAMIENTO", "CAMARA_COMERCIO", "TESORO"]
    assert (lines[0]["alloc_amount"], lines[0]["alloc_penalty"]) == (D("100"), D("10"))


# ======================================================== L2: single payment

def test_initiate_payment_creates_one_collector_payment():
    src = _src("modules/fiscal_services/services/bundle_workflow_service.py")
    body = src[src.index("async def initiate_payment"):src.index("async def locked_processing_mode")]
    assert body.count("create_collector_payment(") == 1
    assert "for entity_code, entity_obligations in entity_groups.items()" not in body
    assert "registry.initiate_payment" not in body
    assert "remaining_due(ob)" in body  # partly paid obligations only owe the rest
    assert "LicencePaymentService.payment_response(" in body


def test_payment_response_shape_is_backward_compatible():
    pay = {"payment_id": "p1", "payment_reference": "CSH-20271201-ABC", "redirect_url": None,
           "requires_action": True, "action_type": "agent_validation_cash",
           "total_amount": D("300"), "collector_entity_code": "TESORO",
           "beneficiaries": [{"entity_code": "AYUNTAMIENTO", "subtotal": 100.0, "count": 1},
                             {"entity_code": "TESORO", "subtotal": 200.0, "count": 2}]}
    out = LicencePaymentService.payment_response(
        pay, service_request_id="sr", payment_method="cash", processing_mode="per_line",
        obligations_count=3,
    )
    for key in ("success", "service_request_id", "payment_id", "payment_ids", "payment_reference",
                "redirect_url", "requires_action", "action_type", "total_amount",
                "obligations_count", "processing_mode", "entity_payments",
                "message_es", "message_fr", "message_en"):
        assert key in out
    assert out["payment_ids"] == ["p1"] and out["payment_reference"].startswith("CSH-")
    assert out["entity_payments"]["AYUNTAMIENTO"] == {"count": 1, "amount": 100.0}
    assert out["slip_url"] == "/api/v1/payments/p1/slip"
    assert out["action_type"] == "agent_validation"
    gw = LicencePaymentService.payment_response(
        {**pay, "redirect_url": "https://pay.example/x", "requires_action": False, "action_type": None},
        service_request_id="sr", payment_method="mobile_money", processing_mode="per_line",
        obligations_count=3,
    )
    assert gw["redirect_url"] == "https://pay.example/x" and gw["slip_url"] is None


def test_create_collector_payment_one_payment_and_allocations(monkeypatch):
    from app.modules.payments.services.processors import registry as reg_mod

    calls = []

    class _Result:
        success = True
        payment_id = str(uuid4())
        external_reference = "CSH-20271201120000-ABCD1234"
        redirect_url = None
        requires_action = True
        action_type = "agent_validation_cash"
        error = None
        expires_at = None
        metadata = {}

    class _Registry:
        async def initiate_payment(self, _conn, ctx):
            calls.append(ctx)
            return _Result()

    monkeypatch.setattr(reg_mod, "payment_processor_registry", _Registry())
    conn = FakeConn()
    lines = [
        {"id": uuid4(), "fee_type": "tesoro", "beneficiary_entity_code": "TESORO",
         "alloc_amount": D("200"), "alloc_penalty": D("0"), "ministry_id": 91, "fiscal_service_id": 7},
        {"id": uuid4(), "fee_type": "municipal", "beneficiary_entity_code": "AYUNTAMIENTO",
         "alloc_amount": D("100"), "alloc_penalty": D("5"), "ministry_id": 107, "fiscal_service_id": 8},
    ]
    out = run(LicencePaymentService.create_collector_payment(
        conn, license_row=_lic(), service_request_id=uuid4(), lines=lines,
        payment_method="cash", user_id=uuid4(), processing_mode="per_line",
        collector="TESORO", collector_fee_type="tesoro",
    ))
    assert len(calls) == 1
    ctx = calls[0]
    assert ctx.amount == D("305") and ctx.metadata == {"target_entity_code": "TESORO"}
    assert {b["entity_code"] for b in ctx.tariff_breakdown["beneficiaries"]} == {"TESORO", "AYUNTAMIENTO"}
    assert ctx.tariff_breakdown["target_entity"] == "TESORO"  # receipt bundle detection
    assert "total_amount" not in ctx.tariff_breakdown  # would override the processor amount
    alloc = [a for s, a in conn.sql if "INSERT INTO payment_allocations" in s]
    assert len(alloc) == 1 and len(alloc[0][1]) == 2
    assert out["payment_reference"].startswith("CSH-") and out["total_amount"] == D("305")


# ======================================================== L2: completion

def test_completion_without_allocations_is_legacy():
    conn = FakeConn(vals={"FROM payment_allocations WHERE payment_id": False})
    assert run(LicencePaymentService.apply_completed_payment(conn, uuid4())) is None


def test_completion_is_idempotent_and_locks_licence_first():
    lid = uuid4()
    conn = FakeConn(
        vals={"FROM payment_allocations WHERE payment_id": True},
        fetches={"SELECT DISTINCT lo.license_id": [{"license_id": lid}]},
    )
    out = run(LicencePaymentService.apply_completed_payment(conn, uuid4()))
    assert out == {"paid_obligations": [], "license_ids": []}
    assert conn.index("FOR UPDATE") < conn.index("UPDATE payment_allocations")


def test_completion_only_full_coverage_becomes_paid():
    lid, ob1, ob2, inst = uuid4(), uuid4(), uuid4(), uuid4()
    applied = [
        {"obligation_id": ob1, "amount": D("60"), "penalty_amount": D("0"), "installment_id": inst},
        {"obligation_id": ob2, "amount": D("40"), "penalty_amount": D("0"), "installment_id": inst},
    ]
    paid_row = {"id": ob2, "license_id": lid, "status": "paid"}
    conn = FakeConn(
        vals={"FROM payment_allocations WHERE payment_id": True, "COUNT(*) FROM license_payment_installments": 1},
        rows={"UPDATE license_payment_plans": {"id": uuid4(), "license_id": lid,
                                                "installments_count": 3, "status": "active"},
              "INSERT INTO license_compliance_events": {"id": uuid4()}},
        fetches={
            # installments first: its UPDATE also contains "SET status = 'paid', paid_at"
            "UPDATE license_payment_installments": [{"id": inst, "plan_id": uuid4(), "seq": 1}],
            "SELECT DISTINCT lo.license_id": [{"license_id": lid}],
            "UPDATE payment_allocations": applied,
            "SET status = 'paid', paid_at": [paid_row],
        },
    )
    out = run(LicencePaymentService.apply_completed_payment(conn, uuid4(), user_id=uuid4()))
    assert out["paid_obligations"] == [paid_row] and out["license_ids"] == [lid]
    paid_sql = next(s for s, _a in conn.sql
                    if "SET status = 'paid', paid_at" in s and "license_obligations" in s)
    assert "amount_paid >= amount + penalty_amount" in paid_sql
    assert "'selected'" in paid_sql  # plan obligations are 'selected'
    inc = next(s for s, _a in conn.sql if "SET amount_paid = lo.amount_paid + x.total" in s)
    assert "GROUP BY obligation_id" in inc
    # tranche 1 paid → plan amount_paid += 100, plan still open (1 tranche left)
    plan_upd = next(a for s, a in conn.sql if "UPDATE license_payment_plans" in s and "amount_paid + $2" in s)
    assert plan_upd[1] == D("100")
    assert not any("SET status = 'completed'" in s for s, _a in conn.sql)


def test_on_payment_completed_routes_only_fully_paid(monkeypatch):
    lid, other = uuid4(), uuid4()
    routed, refreshed = [], []

    async def apply(_c, _pid, paid_at=None, user_id=None):
        return {"paid_obligations": [{"id": uuid4(), "license_id": lid}], "license_ids": [lid, other]}

    async def route(_c, obls, license_row, user_id=None):
        routed.extend(obls)
        return obls

    async def counters(_c, license_id, user_id=None):
        refreshed.append(license_id)

    from app.modules.fiscal_services.services import obligation_routing_service as ors
    monkeypatch.setattr(LicencePaymentService, "apply_completed_payment", staticmethod(apply))
    monkeypatch.setattr(ors.ObligationRoutingService, "route_paid_obligations", staticmethod(route))
    monkeypatch.setattr(LicenseService, "update_license_counters", staticmethod(counters))
    conn = FakeConn(
        rows={"SELECT id, fee_type, paid_at FROM service_payments": {"id": uuid4(), "fee_type": "tesoro", "paid_at": None}},
        fetches={"FROM commercial_licenses cl": [{"id": lid, "processing_mode": "per_line"}]},
    )
    assert run(LicenseService.on_payment_completed(conn, str(uuid4()))) == 1
    assert len(routed) == 1
    assert refreshed == [other]  # partial coverage: counters refreshed, nothing routed


def test_release_is_instalment_aware(monkeypatch):
    lid, plan = uuid4(), uuid4()
    refreshed, events = [], []

    async def counters(_c, license_id, user_id=None):
        refreshed.append(license_id)

    async def log_event(_c, license_id, event_type, event_data=None, obligation_id=None, triggered_by=None):
        events.append((event_type, event_data))

    monkeypatch.setattr(LicenseService, "update_license_counters", staticmethod(counters))
    monkeypatch.setattr(ls_mod.LicenseRepository, "log_event", staticmethod(log_event))
    conn = FakeConn(fetches={
        "SELECT DISTINCT license_id": [{"license_id": lid}],
        "UPDATE license_payment_installments": [{"id": uuid4(), "plan_id": plan, "seq": 2, "status": "overdue"}],
        "FROM license_payment_plans WHERE id = ANY": [{"id": plan, "license_id": lid}],
    })
    n = run(LicenseService.release_payment_obligations(conn, uuid4(), reason="expired"))
    assert n == 1 and refreshed == [lid]
    assert events[0][0] == "payment_released" and events[0][1]["installment_seq"] == 2
    q = next(s for s, _a in conn.sql if "SELECT DISTINCT license_id" in s)
    assert "license_payment_installments" in q
    rel = next(s for s, _a in conn.sql if "UPDATE license_payment_installments" in s)
    assert "status = 'payment_pending'" in rel and "'overdue' ELSE 'pending'" in rel


def _counts(**kw):
    base = dict(paid=0, settled=0, delivered=0, active=4, overdue=0,
                amount_paid=0, penalty_total=0, overdue_installments=0)
    base.update(kw)
    return base


@pytest.mark.parametrize("counts,old,expected", [
    (_counts(paid=1, overdue_installments=1), "partial", "overdue"),
    (_counts(paid=4, settled=4, overdue_installments=1), "overdue", "paid"),
    (_counts(paid=1), "overdue", "partial"),
    (_counts(), "open", "open"),
])
def test_missed_instalment_sets_licence_overdue(monkeypatch, counts, old, expected):
    lid = uuid4()
    saved = {}

    async def get_license(_c, _id):
        return {"id": lid, "status": old, "obligations_total": 4, "company_id": None,
                "service_request_id": None, "fiscal_year": 2027}

    async def update_license(_c, _id, data):
        saved.update(data)
        return data

    async def log_event(*_a, **_k):
        return {}

    monkeypatch.setattr(ls_mod.LicenseRepository, "get_license", staticmethod(get_license))
    monkeypatch.setattr(ls_mod.LicenseRepository, "update_license", staticmethod(update_license))
    monkeypatch.setattr(ls_mod.LicenseRepository, "log_event", staticmethod(log_event))
    monkeypatch.setattr(LicenseService, "_publish_license_event", staticmethod(lambda *a, **k: None))
    conn = FakeConn(rows={"FROM license_obligations": counts})
    run(LicenseService.update_license_counters(conn, lid))
    assert saved.get("status", old) == expected


def test_counter_amount_paid_sums_received_money():
    src = _src("modules/fiscal_services/services/license_service.py")
    assert "COALESCE(SUM(amount_paid), 0) as amount_paid" in src
    assert "overdue_installments" in src


# ======================================================== L3: plan lifecycle

def _plan_conn(**over):
    lid = over.pop("lid", uuid4())
    rows = {"FROM commercial_licenses WHERE id = $1 FOR UPDATE NOWAIT": _lic(id=lid)}
    rows.update(over.pop("rows", {}))
    return FakeConn(rows=rows, vals=over.pop("vals", {}), fetches=over.pop("fetches", {})), lid


def test_create_plan_refuses_second_active_plan(monkeypatch):
    async def ok(*_a, **_k):
        return None
    from app.modules.fiscal_services.services.bundle_workflow_service import BundleWorkflowService
    monkeypatch.setattr(BundleWorkflowService, "assert_processing_mode_allowed", staticmethod(ok))
    conn, lid = _plan_conn(vals={"WHERE license_id = $1 AND status = 'active'": 1})
    with pytest.raises(ValueError, match="PLAN_ALREADY_ACTIVE"):
        run(LicencePaymentService.create_plan(conn, lid, uuid4(), 3, "per_line"))


def test_create_plan_window_error_carries_max_count(monkeypatch):
    async def ok(*_a, **_k):
        return None
    from app.modules.fiscal_services.services.bundle_workflow_service import BundleWorkflowService
    monkeypatch.setattr(BundleWorkflowService, "assert_processing_mode_allowed", staticmethod(ok))

    class _Today(date):
        @classmethod
        def today(cls):
            return date(2027, 3, 1)

    monkeypatch.setattr(lps, "date", _Today)
    ob = {"id": uuid4(), "fee_type": "tesoro", "amount": D("300000"), "penalty_amount": D("0"),
          "amount_paid": D("0"), "status": "pending"}
    conn, lid = _plan_conn(
        rows={"FROM service_bundles": BUNDLE},
        fetches={"FROM license_obligations lo": [ob]},
    )
    with pytest.raises(ValueError, match="INSTALLMENT_WINDOW_EXCEEDED:2"):
        run(LicencePaymentService.create_plan(conn, lid, uuid4(), 4, "per_line"))


def test_create_plan_consolidated_requires_every_obligation(monkeypatch):
    async def ok(*_a, **_k):
        return None
    from app.modules.fiscal_services.services.bundle_workflow_service import BundleWorkflowService
    monkeypatch.setattr(BundleWorkflowService, "assert_processing_mode_allowed", staticmethod(ok))
    a, b = uuid4(), uuid4()
    obls = [{"id": x, "fee_type": "tesoro", "amount": D("1000"), "penalty_amount": D("0"),
             "amount_paid": D("0"), "status": "pending"} for x in (a, b)]
    conn, lid = _plan_conn(fetches={"FROM license_obligations lo": obls})
    with pytest.raises(ValueError, match="CONSOLIDATED_REQUIRES_ALL"):
        run(LicencePaymentService.create_plan(conn, lid, uuid4(), 2, "consolidated", [a]))


def _inst(seq, status):
    return {"id": uuid4(), "seq": seq, "status": status, "amount": D("1000"), "due_date": date(2027, seq, 1)}


@pytest.mark.parametrize("installments,seq,code", [
    ([_inst(1, "pending"), _inst(2, "pending")], 2, "INSTALLMENT_OUT_OF_ORDER"),
    ([_inst(1, "payment_pending"), _inst(2, "pending")], 1, "PAYMENT_ALREADY_IN_PROGRESS"),
    ([_inst(1, "paid"), _inst(2, "pending")], 1, "INSTALLMENT_NOT_PAYABLE"),
    ([_inst(1, "paid")], 5, "INSTALLMENT_NOT_FOUND"),
])
def test_pay_installment_guards(installments, seq, code):
    plan = {"id": uuid4(), "status": "active", "obligation_ids": [], "installments_count": 2,
            "processing_mode": "per_line"}
    conn, lid = _plan_conn(
        rows={"FROM license_payment_plans": plan},
        fetches={"FROM license_payment_installments": installments},
    )
    with pytest.raises(ValueError, match=code):
        run(LicencePaymentService.pay_installment(conn, lid, plan["id"], seq, uuid4(), "cash"))


def test_pay_installment_inactive_plan():
    conn, lid = _plan_conn(rows={"FROM license_payment_plans": {"id": uuid4(), "status": "defaulted"}})
    with pytest.raises(ValueError, match="PLAN_NOT_ACTIVE"):
        run(LicencePaymentService.pay_installment(conn, lid, uuid4(), 1, uuid4(), "cash"))


def test_pay_installment_prorata_and_last_tranche_closes(monkeypatch):
    ob1, ob2 = uuid4(), uuid4()
    plan = {"id": uuid4(), "status": "active", "obligation_ids": [ob1, ob2],
            "installments_count": 2, "processing_mode": "per_line"}
    obls = [
        {"id": ob1, "fee_type": "tesoro", "amount": D("700"), "penalty_amount": D("0"), "amount_paid": D("350")},
        {"id": ob2, "fee_type": "municipal", "amount": D("301"), "penalty_amount": D("0"), "amount_paid": D("150")},
    ]
    captured = {}

    async def collector(_c, _b=None):
        return "TESORO", "tesoro"

    async def sr(_c, **kw):
        return uuid4()

    async def pay(_c, **kw):
        captured.update(kw)
        total = sum(ln["alloc_amount"] + ln["alloc_penalty"] for ln in kw["lines"])
        return {"payment_id": str(uuid4()), "payment_reference": "CSH-X", "redirect_url": None,
                "requires_action": True, "action_type": None, "total_amount": total,
                "beneficiaries": [], "collector_entity_code": "TESORO"}

    async def log_event(*_a, **_k):
        return {}

    monkeypatch.setattr(LicencePaymentService, "collector", staticmethod(collector))
    monkeypatch.setattr(LicencePaymentService, "create_bundle_request", staticmethod(sr))
    monkeypatch.setattr(LicencePaymentService, "create_collector_payment", staticmethod(pay))
    monkeypatch.setattr(lps.LicenseRepository, "log_event", staticmethod(log_event))
    conn, lid = _plan_conn(
        rows={"FROM license_payment_plans": plan},
        fetches={
            "FROM license_payment_installments": [_inst(1, "paid"), _inst(2, "overdue")],
            "FROM license_obligations lo": obls,
            "v_obligation_routing": ROUTING,
        },
    )
    out = run(LicencePaymentService.pay_installment(conn, lid, plan["id"], 2, uuid4(), "cash"))
    # last tranche = everything still owed (501), not the stored 1000
    assert out["total_amount"] == 501.0 and out["installment_seq"] == 2
    portions = {ln["id"]: ln["alloc_amount"] for ln in captured["lines"]}
    assert portions == {ob1: D("350"), ob2: D("151")}
    assert captured["installment"]["seq"] == 2


def test_cancel_plan_rules():
    plan = {"id": uuid4(), "status": "active", "obligation_ids": [], "amount_paid": D("0")}
    conn, lid = _plan_conn(rows={"FROM license_payment_plans": plan,
                                 "FROM license_payment_installments WHERE plan_id": {"paid": 1, "in_flight": 0}})
    with pytest.raises(ValueError, match="PLAN_ALREADY_STARTED"):
        run(LicencePaymentService.cancel_plan(conn, lid, plan["id"], uuid4(), privileged=False))
    conn, lid = _plan_conn(rows={"FROM license_payment_plans": plan,
                                 "FROM license_payment_installments WHERE plan_id": {"paid": 0, "in_flight": 1}})
    with pytest.raises(ValueError, match="PLAN_PAYMENT_IN_PROGRESS"):
        run(LicencePaymentService.cancel_plan(conn, lid, plan["id"], uuid4(), privileged=True))


def test_installment_job_marks_overdue_defaults_and_notifies():
    src = _src("modules/fiscal_services/services/licence_payment_service.py")
    job = src[src.index("async def run_installment_job"):src.index("async def _notify")]
    assert "i.status = 'pending' AND i.due_date < CURRENT_DATE" in job
    assert "i.due_date + $1::int < CURRENT_DATE" in job  # grace period
    assert "SET status = 'overdue'" in job and "status = 'selected'" in job
    assert "update_license_counters" in job
    sched = (APP / "core" / "scheduler.py").read_text(encoding="utf-8")
    assert "pg_try_advisory_lock(hashtext('licence-installments'))" in sched
    assert "pg_advisory_unlock(hashtext('licence-installments'))" in sched


def test_notifications_use_dedicated_instalment_events():
    # L4 (migration 348): instalments have their own events and templates.
    src = _src("modules/fiscal_services/services/licence_payment_service.py")
    assert "EventType.INSTALLMENT_REMINDER" in src and "EventType.INSTALLMENT_OVERDUE" in src
    assert "EventType.INSTALLMENT_PLAN_DEFAULTED" in src


# ======================================================== visibility / reversements

def test_beneficiary_access_scoping():
    assert pas.BeneficiaryAccess(True, None).beneficiary_filter(None) is None
    assert pas.BeneficiaryAccess(True, None).beneficiary_filter("ayuntamiento") == "AYUNTAMIENTO"
    sup = pas.BeneficiaryAccess(False, "AYUNTAMIENTO")
    assert sup.beneficiary_filter(None) == "AYUNTAMIENTO"
    with pytest.raises(PermissionError):
        sup.beneficiary_filter("TESORO")
    with pytest.raises(PermissionError):
        pas.BeneficiaryAccess(False, None).beneficiary_filter(None)


def test_date_window_bounds():
    _f, _t, start, end = pas.date_window(date(2027, 1, 1), date(2027, 1, 31))
    assert (end - start).days == 31
    with pytest.raises(ValueError, match="INVALID_DATE_RANGE"):
        pas.date_window(date(2027, 2, 1), date(2027, 1, 1))
    with pytest.raises(ValueError, match="DATE_RANGE_TOO_LARGE"):
        pas.date_window(date(2025, 1, 1), date(2027, 1, 1))


def test_reversement_basis_only_completed_and_period_checked():
    with pytest.raises(ValueError, match="INVALID_PERIOD"):
        run(pas.reversement_basis(FakeConn(), start=None, end=None, beneficiary=None, period="hour"))
    conn = FakeConn()
    now = datetime.now(timezone.utc)
    run(pas.reversement_basis(conn, start=now, end=now, beneficiary="CAMARA_COMERCIO", period="month"))
    sql, args = conn.sql[0]
    # F3: shares view, money really held (cash counted / electronic completed)
    assert "FROM v_payment_shares s" in sql and "s.is_held AND NOT s.is_reversed" in sql
    assert args[2] == "CAMARA_COMERCIO" and args[3] == "month"


def test_analyst_beneficiary_tool_scoped_and_fail_closed():
    from app.modules.shared.services.analyst_scope import AnalystScope, ScopeDenied
    from app.modules.shared.services.supervisor_collection_tools import COLLECTION_FUNCTION_MAP

    fn = COLLECTION_FUNCTION_MAP["get_beneficiary_allocations"]
    with pytest.raises(ScopeDenied):
        run(fn(FakeConn()))
    conn = FakeConn()
    run(fn(conn, _scope=AnalystScope(user_id="u", is_admin=False, entity_codes=("AYUNTAMIENTO",))))
    sql, args = conn.sql[0]
    assert "s.beneficiary_entity_code = ANY(" in sql and ["AYUNTAMIENTO"] in args


def test_routes_registered():
    from app.modules.fiscal_services.api.license_payment_plan_routes import router
    paths = {(r.path, tuple(sorted(r.methods))) for r in router.routes}
    assert ("/licenses/{license_id}/payment-options", ("GET",)) in paths
    assert ("/licenses/{license_id}/payment-plans", ("POST",)) in paths
    assert ("/licenses/{license_id}/payment-plans/active", ("GET",)) in paths
    assert ("/licenses/{license_id}/payment-plans/{plan_id}/installments/{seq}/pay", ("POST",)) in paths
    assert ("/licenses/{license_id}/payment-plans/{plan_id}", ("DELETE",)) in paths
    from app.modules.service_requests.api.admin_routes import router as admin
    admin_paths = {r.path for r in admin.routes}
    assert "/admin/service-requests/treasury/stats/beneficiaries" in admin_paths
    assert "/admin/service-requests/treasury/reversements" in admin_paths
    assert "license_payment_plan_routes" in (APP / "main.py").read_text(encoding="utf-8")


def test_stranger_gets_404_not_403():
    from fastapi import HTTPException
    from app.modules.fiscal_services.api.license_payment_plan_routes import _assert_member
    with pytest.raises(HTTPException) as exc:
        run(_assert_member(FakeConn(), uuid4(), uuid4()))
    assert exc.value.status_code == 404


def test_error_codes_mapped():
    from app.modules.fiscal_services.api.bundle_workflow_routes import _error_detail, _error_status
    from app.modules.fiscal_services.api.license_payment_plan_routes import _fail
    for code, status in [("PLAN_ALREADY_ACTIVE", 409), ("INSTALLMENT_OUT_OF_ORDER", 409),
                         ("PLAN_NOT_FOUND", 404), ("INSTALLMENT_WINDOW_EXCEEDED", 422),
                         ("INSTALLMENTS_NOT_ELIGIBLE", 422)]:
        assert _error_status(code) == status
        assert _error_detail(code)["message_en"] != "Unknown error"
    exc = _fail(ValueError("INSTALLMENT_WINDOW_EXCEEDED:3"))
    assert exc.detail["max_installments"] == 3 and exc.status_code == 422


# ======================================================== receipt / slip / field

def test_receipt_groups_items_by_beneficiary():
    from app.modules.payments.services.receipt_service import receipt_service
    details = {
        "target_entity": "TESORO", "collector_entity": "TESORO", "license_id": "x",
        "obligations": [
            {"id": "1", "fee_type": "tesoro", "amount": 200, "penalty": 0, "name": "Licencia", "beneficiary": "TESORO"},
            {"id": "2", "fee_type": "municipal", "amount": 100, "penalty": 5, "name": "Tasa", "beneficiary": "AYUNTAMIENTO"},
        ],
        "beneficiaries": [{"entity_code": "AYUNTAMIENTO", "subtotal": 105, "count": 1},
                          {"entity_code": "TESORO", "subtotal": 200, "count": 1}],
        "installment": {"seq": 2, "count": 4},
    }
    out = receipt_service._parse_calculation_details(details)
    names = [s["name_es"] for s in out["supplements"]]
    assert names == ["Ayuntamiento - Subtotal", "Tasa", "Tesoro Publico - Subtotal", "Licencia"]
    assert [s.get("is_group", False) for s in out["supplements"]] == [True, False, True, False]
    assert out["total_amount"] == 305 and out["supplements_total"] == 300
    assert "cuota 2/4" in out["base_description"]


def test_slip_lists_split_by_beneficiary():
    from app.modules.payments.services import payment_slip_service as slip
    from app.modules.payments.services.receipt_service import receipt_service
    template = receipt_service.env.get_template("payment_slip.html")
    html = template.render(
        language="es", texts=slip.SLIP_TRANSLATIONS["es"], payment_reference="CSH-1",
        amount="305 XAF", method="Efectivo", where="Malabo", issued_at="now",
        allocations=[{"entity_name": "Ayuntamiento", "subtotal": "105 XAF",
                      "items": [{"name": "Tasa", "amount": "105 XAF"}]}],
    )
    assert "Reparto por beneficiario" in html and "Ayuntamiento" in html and "Tasa" in html
    src = _src("modules/payments/services/payment_slip_service.py")
    assert "COALESCE(sp.treasury_location_id, sr.entity_location_id)" in src


def test_field_collection_allocates_and_no_longer_takes_first_ministry():
    src = _src("modules/inspections/services/collection_service.py")
    assert "ministry_id = obls[0][\"ministry_id\"]" not in src
    assert "LicencePaymentService.insert_allocations(conn, payment_id, lines)" in src
    assert "remaining_due(o)" in src


def test_treasury_queue_lists_allocations():
    src = _src("modules/service_requests/api/admin_routes.py")
    assert "FROM payment_allocations pa" in src and "beneficiary_entity_code" in src


# ======================================================== migration 347

def test_migration_347_shape_and_idempotency():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert sql.strip().startswith("--") and "BEGIN;" in sql and sql.rstrip().endswith("COMMIT;")
    for needle in (
        "CREATE TABLE IF NOT EXISTS payment_allocations",
        "REFERENCES service_payments(id) ON DELETE CASCADE",
        "UNIQUE (payment_id, obligation_id)",
        "idx_payment_allocations_obligation",
        "idx_payment_allocations_beneficiary",
        "ADD COLUMN IF NOT EXISTS amount_paid numeric(18,2) NOT NULL DEFAULT 0",
        "CHECK (amount_paid >= 0)",
        "CHECK (installments_count BETWEEN 2 AND 12)",
        "idx_license_payment_plans_one_active",
        "WHERE status = 'active'",
        "UNIQUE (plan_id, seq)",
        "'payment_collection'",
        "ON CONFLICT (payment_id, obligation_id) DO NOTHING",
        "COALESCE(fm.entity_code, 'TESORO')",
        "routing_role = 'payment_validator'",
        "'installment_plan_defaulted'",
        "WHERE NOT EXISTS",
    ):
        assert needle in sql, needle
    # every event type of 346 is kept when the CHECK is redefined
    for ev in ("'license_paid'", "'payment_released'", "'waived'", "'config_changed'"):
        assert ev in sql


# ------------------------------------------------------------ security review fixes

def test_privileged_cancel_reserved_to_global_admin():
    import asyncio
    from types import SimpleNamespace
    from app.modules.fiscal_services.api import license_payment_plan_routes as r

    class Perm:
        async def has_permission(self, *a, **k):
            return True  # scoped supervisor holding manage_bundles

    for role, expected in (("admin", True), ("supervisor", False), ("agent", False), (None, False)):
        user = SimpleNamespace(id="u", role=role)
        assert asyncio.run(r._can_manage(user, Perm())) is expected, role


def test_plan_never_defaulted_with_tranche_in_flight():
    from pathlib import Path
    from app.modules.fiscal_services.services import licence_payment_service as s
    src = Path(s.__file__).read_text(encoding="utf-8")
    block = src[src.index("SET status = 'defaulted'"):src.index("RETURNING p.id, p.license_id, p.obligation_ids")]
    assert "f.status = 'payment_pending'" in block and "NOT EXISTS" in block
