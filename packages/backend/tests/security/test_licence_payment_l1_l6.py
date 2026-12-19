"""
Phase L — licence payment fixes, steps L1 + L6 (2026-12-18, migration 346).

L1: a rejected / expired / failed / cancelled payment never released its
licence obligations (16 stuck in payment_pending), a bundle request whose
splits were all rejected blocked the licence forever, Mode B was only
enforced by the web wizard and the processing mode was overwritten at every
payment.
L6: paying everything set the licence 'complete' and issued the licence
certificate before any ministry processed anything. Now 'paid' issues a
payment attestation (registry QR, live progress); only 'complete' (every
obligation processed) issues the certificate.
"""

import asyncio
import contextlib
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.modules.fiscal_services.models.licenses import (
    SETTLED_LICENSE_STATUSES,
    LicenseStatus,
)
from app.modules.fiscal_services.services import license_service as ls_mod
from app.modules.fiscal_services.services.bundle_workflow_service import (
    BundleWorkflowService,
)
from app.modules.fiscal_services.services.license_service import LicenseService
from app.modules.shared.services import document_registry

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"
MIGRATION = BACKEND / "database" / "migrations" / "346_licence_payment_fixes.sql"


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


def run(coro):
    return asyncio.run(coro)


class FakeConn:
    """asyncpg stand-in routing by SQL substring; records SQL + tx depth."""

    def __init__(self, rows=None, vals=None, fetches=None):
        self.rows = rows or {}
        self.vals = vals or {}
        self.fetches = fetches or {}
        self.sql = []
        self.tx_log = []
        self.depth = 0

    @contextlib.asynccontextmanager
    async def _tx(self):
        self.depth += 1
        self.tx_log.append("begin")
        try:
            yield self
        except BaseException:
            self.tx_log.append("rollback")
            raise
        else:
            self.tx_log.append("commit")
        finally:
            self.depth -= 1

    def transaction(self, **_kw):
        return self._tx()

    @staticmethod
    def _match(table, sql, args):
        for key, value in table.items():
            if key in sql:
                return value(sql, args) if callable(value) else value
        return None

    async def fetchrow(self, sql, *args):
        self.sql.append((sql, args, self.depth))
        return self._match(self.rows, sql, args)

    async def fetchval(self, sql, *args):
        self.sql.append((sql, args, self.depth))
        return self._match(self.vals, sql, args)

    async def fetch(self, sql, *args):
        self.sql.append((sql, args, self.depth))
        return self._match(self.fetches, sql, args) or []

    async def execute(self, sql, *args):
        self.sql.append((sql, args, self.depth))
        return "OK"


# =================================================================== L6 status

def _counts(**kw):
    base = dict(paid=0, settled=0, delivered=0, active=4, overdue=0,
                amount_paid=0, penalty_total=0, overdue_installments=0)
    base.update(kw)
    return base


@pytest.fixture
def counters(monkeypatch):
    """Run update_license_counters against stubbed repository + EventBus."""
    state = {"updates": [], "events": [], "published": []}

    def setup(old_status, counts):
        lic = {"id": uuid4(), "status": old_status, "obligations_total": counts["active"],
               "company_id": uuid4(), "service_request_id": None,
               "fiscal_year": 2026, "company_name": "ACME"}

        async def get_license(_c, _id):
            return lic

        async def update_license(_c, _id, data):
            state["updates"].append(data)
            return {**lic, **data}

        async def log_event(_c, _lid, event_type, event_data=None, **_kw):
            state["events"].append((event_type, event_data))
            return {}

        monkeypatch.setattr(ls_mod.LicenseRepository, "get_license", get_license)
        monkeypatch.setattr(ls_mod.LicenseRepository, "update_license", update_license)
        monkeypatch.setattr(ls_mod.LicenseRepository, "log_event", log_event)
        monkeypatch.setattr(
            LicenseService, "_publish_license_event",
            staticmethod(lambda name, *a, **k: state["published"].append(name)),
        )
        conn = FakeConn(rows={"FROM license_obligations": counts,
                              "FROM users u": {"id": uuid4(), "email": "o@x.test",
                                               "first_name": "A", "last_name": "B"}})
        return conn, lic

    state["setup"] = setup
    return state


def test_all_settled_but_not_processed_is_paid_not_complete(counters):
    conn, lic = counters["setup"]("partial", _counts(paid=4, settled=4, delivered=1))
    out = run(LicenseService.update_license_counters(conn, lic["id"]))
    assert out["status"] == "paid"
    assert "completed_at" not in counters["updates"][0]
    assert counters["events"][0][0] == "license_paid"
    assert counters["published"] == ["LICENSE_PAID"]


def test_all_processed_is_complete_and_publishes_certificate(counters):
    conn, lic = counters["setup"]("paid", _counts(paid=4, settled=4, delivered=4))
    out = run(LicenseService.update_license_counters(conn, lic["id"]))
    assert out["status"] == "complete"
    assert "completed_at" in counters["updates"][0]
    assert counters["events"][0][0] == "license_completed"
    # attestation already issued at 'paid' → only the certificate event
    assert counters["published"] == ["LICENSE_COMPLETED"]


def test_straight_to_complete_issues_attestation_and_certificate(counters):
    conn, lic = counters["setup"]("partial", _counts(paid=4, settled=4, delivered=4))
    run(LicenseService.update_license_counters(conn, lic["id"]))
    assert counters["published"] == ["LICENSE_PAID", "LICENSE_COMPLETED"]


def test_waived_obligations_count_as_settled(counters):
    conn, lic = counters["setup"]("partial", _counts(paid=3, settled=4, delivered=1))
    out = run(LicenseService.update_license_counters(conn, lic["id"]))
    assert out["status"] == "paid"


def test_partial_and_admin_statuses_unchanged(counters):
    conn, lic = counters["setup"]("open", _counts(paid=2, settled=2, delivered=0))
    assert run(LicenseService.update_license_counters(conn, lic["id"]))["status"] == "partial"
    conn, lic = counters["setup"]("suspended", _counts(paid=4, settled=4, delivered=4))
    assert run(LicenseService.update_license_counters(conn, lic["id"]))["status"] == "suspended"


def test_counter_query_uses_active_settled_delivered():
    src = _src("modules/fiscal_services/services/license_service.py")
    assert "status IN ('paid','processing','completed','waived')" in src
    assert "status IN ('completed','waived')) as delivered" in src
    assert "status <> 'cancelled') as active" in src


def test_paid_status_is_declared_everywhere():
    assert LicenseStatus.paid.value == "paid"
    assert SETTLED_LICENSE_STATUSES == {"paid", "complete"}
    assert '"paid": ["closed"]' in _src("modules/fiscal_services/services/license_service.py")
    # renewal / reminders: a paid licence is fiscally compliant
    assert "status IN ('paid', 'complete') AND fiscal_year = $1" in _src(
        "modules/fiscal_services/api/license_routes.py")
    assert "cl.status IN ('paid', 'complete')" in _src(
        "modules/fiscal_services/services/license_service.py")
    assert "as paid_licenses" in _src("modules/fiscal_services/repositories/license_repository.py")


def test_certificate_still_requires_complete():
    pdf = _src("modules/fiscal_services/services/license_pdf_service.py")
    assert 'if row["status"] != "complete":' in pdf
    verify = _src("modules/payments/api/verify_routes.py")
    assert 'if row["status"] != "complete":' in verify


# ================================================================ L1 release

def test_release_locks_licence_first_then_obligations(monkeypatch):
    lid = uuid4()
    pid = uuid4()
    released = [{"id": uuid4(), "license_id": lid, "status": "overdue",
                 "fee_type": "tesoro", "amount": 1000}]
    calls = {"counters": [], "events": []}

    async def upd(_c, license_id, user_id=None):
        calls["counters"].append(license_id)

    async def batch(_c, license_id, event_type, items, triggered_by=None):
        calls["events"].append((event_type, items))
        return []

    monkeypatch.setattr(LicenseService, "update_license_counters", staticmethod(upd))
    monkeypatch.setattr(ls_mod.LicenseRepository, "log_events_batch", batch)
    conn = FakeConn(fetches={
        "SELECT DISTINCT license_id": [{"license_id": lid}],
        "FOR UPDATE": [{"id": lid}],
        "UPDATE license_obligations": released,
        "FROM service_requests sr": [],
    })
    n = run(LicenseService.release_payment_obligations(conn, str(pid), reason="rejected_by_agent"))
    assert n == 1
    order = [s for s, _a, _d in conn.sql]
    lock_i = next(i for i, s in enumerate(order) if "FOR UPDATE" in s and "commercial_licenses" in s)
    upd_i = next(i for i, s in enumerate(order) if "UPDATE license_obligations" in s)
    assert lock_i < upd_i, "canonical lock order: licence before obligations"
    update_sql = order[upd_i]
    assert "status = 'payment_pending'" in update_sql and "payment_id = NULL" in update_sql
    assert "'overdue' ELSE 'pending'" in update_sql
    assert calls["counters"] == [lid]
    assert calls["events"][0][0] == "payment_released"
    assert calls["events"][0][1][0]["event_data"]["reason"] == "rejected_by_agent"
    assert all(d >= 1 for _s, _a, d in conn.sql), "runs inside a transaction/savepoint"


def test_release_is_idempotent_noop():
    conn = FakeConn(fetches={"FROM service_requests sr": []})
    assert run(LicenseService.release_payment_obligations(conn, uuid4(), reason="x")) == 0
    assert run(LicenseService.release_payment_obligations(conn, [], reason="x")) == 0


@pytest.mark.parametrize("live,done,expect", [
    (1, 0, None), (0, 1, "PAID"), (0, 0, "PAYMENT_FAILED"),
])
def test_settle_bundle_request(live, done, expect):
    sr = uuid4()
    conn = FakeConn(fetches={"FROM service_requests sr": [
        {"id": sr, "live": live, "done": done, "last_paid_at": None}]})
    run(LicenseService._settle_bundle_requests(conn, [uuid4()]))
    updates = [s for s, _a, _d in conn.sql if "UPDATE service_requests" in s]
    if expect is None:
        assert updates == []
    else:
        assert len(updates) == 1 and f"status = '{expect}'" in updates[0]


def test_live_split_definition_excludes_terminal_workflows():
    sql = LicenseService._LIVE_SPLIT_SQL
    for wf in ("rejected_by_agent", "cancelled_by_user", "cancelled_by_agent", "expired", "completed"):
        assert wf in sql
    assert "sp.status IN ('pending', 'processing')" in sql


def test_manual_reject_releases_inside_its_transaction():
    src = _src("modules/payments/services/processors/manual_processor.py")
    block = src[src.index("SET status = 'failed',"):]
    block = block[:block.index("if not updated:")]
    assert "async with db.transaction():" in block
    rel = block.index("release_payment_obligations")
    hook = block.index("await in_tx(db, updated)")
    assert rel < hook


def test_bundle_split_completion_ignores_dead_splits():
    src = _src("modules/payments/services/processors/manual_processor.py")
    q = src[src.index("pending_splits = await db.fetchval"):]
    q = q[:q.index('""", sr_id)')]
    assert "status IN ('pending', 'processing')" in q
    assert "'rejected_by_agent'" in q and "'expired'" in q


@pytest.mark.parametrize("module", [
    "app.modules.payments.services.processors.gateway_processor",
    "app.modules.payments.services.processors.bange_processor",
])
@pytest.mark.parametrize("status,released", [
    ("FAILED", True), ("CANCELLED", True), ("PROCESSING", False), ("COMPLETED", False),
])
def test_gateway_status_update_releases_on_failure(monkeypatch, module, status, released):
    """Failed / cancelled go through GatewayReconciliationService.fail_payment
    (licence lock first, guarded on an open payment, release in the same
    transaction — phase F1); other statuses are a guarded UPDATE only."""
    import importlib
    from app.modules.payments.models.payment import PaymentStatus
    from app.modules.payments.services.gateway_reconciliation_service import (
        GatewayReconciliationService,
    )
    mod = importlib.import_module(module)
    cls = next(v for k, v in vars(mod).items()
               if isinstance(v, type) and k.endswith("Processor") and hasattr(v, "_update_payment_status")
               and v.__module__ == mod.__name__)
    seen = []

    async def fail(_c, pid, st, reason):
        seen.append((pid, st, reason))
        return True

    monkeypatch.setattr(GatewayReconciliationService, "fail_payment", staticmethod(fail))
    conn = FakeConn()
    run(cls._update_payment_status(object.__new__(cls), conn, "pid-1", getattr(PaymentStatus, status)))
    assert bool(seen) is released
    if released:
        assert seen[0][2] == f"gateway_{status.lower()}"
    else:
        upd = next(sql for sql, _a, _d in conn.sql if "UPDATE service_payments" in sql)
        assert "status IN ('pending', 'processing')" in upd


def test_gateway_fail_payment_locks_licences_then_releases(monkeypatch):
    from app.modules.payments.services.gateway_reconciliation_service import (
        GatewayReconciliationService,
    )
    rel = []

    async def release(_c, pid, reason, user_id=None):
        rel.append(reason)
        return 2

    monkeypatch.setattr(LicenseService, "release_payment_obligations", staticmethod(release))
    lic = uuid4()
    conn = FakeConn(
        fetches={"SELECT DISTINCT license_id": [{"license_id": lic}]},
        rows={"FROM service_payments WHERE id = $1 FOR UPDATE": {"id": uuid4(), "status": "processing"}},
    )
    assert run(GatewayReconciliationService.fail_payment(conn, uuid4(), "cancelled", "abandoned_checkout"))
    order = [i for i, (sql, _a, _d) in enumerate(conn.sql)
             if "FROM commercial_licenses" in sql or "FOR UPDATE" in sql and "service_payments" in sql]
    sqls = [conn.sql[i][0] for i in order]
    assert "commercial_licenses" in sqls[0] and "service_payments" in sqls[1]
    assert rel == ["abandoned_checkout"]
    assert conn.tx_log == ["begin", "commit"]


def test_gateway_fail_payment_refuses_a_closed_payment(monkeypatch):
    from app.modules.payments.services.gateway_reconciliation_service import (
        GatewayReconciliationService,
    )
    monkeypatch.setattr(LicenseService, "release_payment_obligations",
                        staticmethod(lambda *a, **k: (_ for _ in ()).throw(AssertionError)))
    conn = FakeConn(rows={"FOR UPDATE": {"id": uuid4(), "status": "completed"}})
    assert run(GatewayReconciliationService.fail_payment(conn, uuid4(), "failed", "x")) is False


def test_sla_expiry_releases_obligations():
    src = _src("modules/payments/services/payment_sla_service.py")
    exp = src[src.index("async def _process_expirations"):src.index("async def _cancel_appointments")]
    assert 'release_payment_obligations(\n            db, [r["payment_id"] for r in expired_payments], reason="expired"' in exp


def _sweep_with_registry(result, cancel_ok=True, abandoned=True):
    from app.modules.payments.services.gateway_reconciliation_service import (
        GatewayReconciliationService,
    )
    calls = {"cancel": 0}

    class FakeRegistry:
        async def check_status(self, db, pid, payment_method=None):
            return result

        async def cancel_payment(self, db, pid, reason=None):
            calls["cancel"] += 1
            return cancel_ok

    conn = FakeConn(fetches={"FROM service_payments sp": [{"id": uuid4(), "abandoned": abandoned}]})
    stats = run(GatewayReconciliationService.sweep(conn, registry=FakeRegistry()))
    return stats, calls, conn


def test_abandoned_gateway_payment_is_verified_then_cancelled():
    from app.modules.payments.models.payment import PaymentStatus
    stats, calls, conn = _sweep_with_registry(SimpleNamespace(status=PaymentStatus.PROCESSING, error=None))
    assert (stats["expired"], calls["cancel"]) == (1, 1)
    sel = next(s for s, _a, _d in conn.sql if "FROM service_payments sp" in s)
    assert "payment_method NOT IN ('cash', 'check')" in sel
    # every electronic payment now (not only licence ones), never one under review
    assert "e.outcome = 'review' AND e.resolved_at IS NULL" in sel


def test_open_gateway_payment_not_yet_abandoned_is_only_polled():
    from app.modules.payments.models.payment import PaymentStatus
    stats, calls, _ = _sweep_with_registry(
        SimpleNamespace(status=PaymentStatus.PROCESSING, error=None), abandoned=False)
    assert (stats["checked"], calls["cancel"]) == (1, 0)


@pytest.mark.parametrize("status,error", [
    ("COMPLETED", None),      # the gateway says paid → completed, never cancelled
    ("PENDING", "timeout"),   # cannot verify → never cancel on doubt
    ("PROCESSING", "timeout"),
    ("CANCELLED", None),
])
def test_abandoned_gateway_payment_not_cancelled_when_unsure(status, error):
    from app.modules.payments.models.payment import PaymentStatus
    stats, calls, _ = _sweep_with_registry(
        SimpleNamespace(status=getattr(PaymentStatus, status), error=error))
    assert (stats["expired"], calls["cancel"]) == (0, 0)


# ======================================================= L1 mode enforcement

def _lic(mode="per_line", status="partial"):
    return {"id": uuid4(), "processing_mode": mode, "status": status,
            "company_id": uuid4(), "fiscal_year": 2026}


def test_mode_locked_after_first_payment():
    conn = FakeConn(vals={"FROM license_obligations": True})
    with pytest.raises(ValueError, match="PROCESSING_MODE_LOCKED:per_line"):
        run(BundleWorkflowService.assert_processing_mode_allowed(conn, _lic(), "consolidated"))
    run(BundleWorkflowService.assert_processing_mode_allowed(conn, _lic(), "per_line"))


def test_mode_free_before_any_payment():
    conn = FakeConn(vals={"FROM license_obligations": False})
    run(BundleWorkflowService.assert_processing_mode_allowed(conn, _lic(), "consolidated"))
    assert run(BundleWorkflowService.locked_processing_mode(conn, _lic(mode=None))) is None


def _initiate_conn(payable_ids, engaged=False, status="open"):
    lic = _lic(status=status)
    return FakeConn(
        rows={"FOR UPDATE NOWAIT": lic},
        vals={"FROM license_obligations": engaged},
        fetches={"status IN ('pending', 'overdue')": [{"id": i} for i in payable_ids]},
    ), lic


def _initiate(conn, lic, mode, selected):
    return run(BundleWorkflowService.initiate_payment(
        conn, license_id=lic["id"], processing_mode=mode, payment_method="cash",
        selected_obligation_ids=selected, user_id=uuid4(),
    ))


def test_consolidated_requires_every_payable_obligation():
    ids = [uuid4(), uuid4(), uuid4()]
    conn, lic = _initiate_conn(ids)
    with pytest.raises(ValueError, match="CONSOLIDATED_REQUIRES_ALL"):
        _initiate(conn, lic, "consolidated", ids[:2])


def test_initiate_refuses_locked_mode_and_settled_licence():
    ids = [uuid4()]
    conn, lic = _initiate_conn(ids, engaged=True)
    with pytest.raises(ValueError, match="PROCESSING_MODE_LOCKED"):
        _initiate(conn, lic, "consolidated", ids)
    conn, lic = _initiate_conn(ids, status="paid")
    with pytest.raises(ValueError, match="LICENSE_NOT_PAYABLE"):
        _initiate(conn, lic, "per_line", ids)
    conn, lic = _initiate_conn(ids)
    with pytest.raises(ValueError, match="INVALID_PROCESSING_MODE"):
        _initiate(conn, lic, "bogus", ids)


def test_processing_mode_no_longer_overwritten():
    src = _src("modules/fiscal_services/services/bundle_workflow_service.py")
    assert 'if license_row["processing_mode"] != processing_mode:' in src
    assert '"processing_mode_locked": locked_mode' in src


def test_route_error_codes_are_trilingual_with_statuses():
    from app.modules.fiscal_services.api import bundle_workflow_routes as r
    for code in ("PROCESSING_MODE_LOCKED", "CONSOLIDATED_REQUIRES_ALL", "LICENSE_NOT_PAID"):
        msgs = r._error_messages[code]
        assert all(msgs[lang] for lang in ("es", "fr", "en"))
    assert r._error_status("PROCESSING_MODE_LOCKED") == 409
    assert r._error_status("CONSOLIDATED_REQUIRES_ALL") == 422


# ================================================== L6 attestation + registry

def test_registry_accepts_payment_attestation():
    assert "payment_attestation" in document_registry.DOC_TYPES
    assert "payment_attestation" not in document_registry.SNAPSHOT_TYPES


@pytest.mark.parametrize("status,state", [
    ("paid", "paid"), ("complete", "complete"), ("closed", "closed"),
    ("partial", None), ("open", None),
])
def test_attestation_view_live_state(status, state):
    row = {"status": status, "fiscal_year": 2026, "amount_paid": 1500,
           "attestation_generated_at": None, "legal_name": "ACME",
           "obligations": 4, "processed": 1}
    conn = FakeConn(rows={"FROM commercial_licenses cl": row})
    view = run(document_registry._attestation_view(conn, uuid4()))
    if state is None:
        assert view is None
    else:
        assert view["state"] == state
        assert view["summary"] == {"fiscal_year": 2026, "obligations": 4, "processed": 1,
                                   "amount_paid": 1500.0, "currency": "XAF"}
        assert set(view) == {"company_name", "document_date", "state", "summary"}


def test_public_view_checks_token_before_db(monkeypatch):
    monkeypatch.setattr(document_registry, "verify_document_token", lambda c, t: False)
    conn = FakeConn()
    assert run(document_registry.public_view(conn, "ABCDEFGHIJKL", "x")) is None
    assert conn.sql == []


def test_attestation_generator_refuses_unpaid_licence():
    from app.modules.fiscal_services.services.license_pdf_service import LicensePDFService
    svc = object.__new__(LicensePDFService)
    conn = FakeConn(rows={"FROM commercial_licenses": {"status": "partial", "fiscal_year": 2026}})
    with pytest.raises(ValueError, match="LICENSE_NOT_PAID"):
        run(svc.generate_payment_attestation(conn, str(uuid4())))
    assert not any("document_verifications" in s for s, _a, _d in conn.sql)


def test_attestation_number_format():
    from app.modules.fiscal_services.services.license_pdf_service import LicensePDFService
    assert LicensePDFService.attestation_number(2026, "ABCDEFGHIJKL") == "ATP-2026-ABCDEFGHIJKL"


def test_attestation_texts_say_it_is_not_the_licence():
    from app.modules.fiscal_services.services.license_pdf_service import LicensePDFService
    texts = LicensePDFService.ATTESTATION_OVERRIDES
    assert set(texts) == {"es", "fr", "en"}
    assert "NO es la licencia" in texts["es"]["disclaimer"]
    assert "PAS la licence" in texts["fr"]["disclaimer"]
    assert "NOT the" in texts["en"]["disclaimer"]


def test_attestation_endpoint_ownership_and_409():
    from app.modules.fiscal_services.api import bundle_workflow_routes as r
    user = SimpleNamespace(id=str(uuid4()))
    not_owner = FakeConn(vals={"FROM user_company_roles": None})
    with pytest.raises(HTTPException) as exc:
        run(r.download_my_payment_attestation(str(uuid4()), "es", user, not_owner))
    assert exc.value.status_code == 403
    unpaid = FakeConn(vals={"FROM user_company_roles": 1, "FROM commercial_licenses": None})
    with pytest.raises(HTTPException) as exc:
        run(r.download_my_payment_attestation(str(uuid4()), "es", user, unpaid))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "LICENSE_NOT_PAID"
    q = next(s for s, _a, _d in unpaid.sql if "FROM commercial_licenses" in s)
    assert "status IN ('paid', 'complete')" in q


def test_attestation_handler_wired_and_first_issue_only():
    main = (APP / "main.py").read_text(encoding="utf-8")
    assert "EventBus.subscribe(EventType.LICENSE_PAID, _handle_bundle_pdf)" in main
    assert 'if event_type == "license.paid":' in main
    # published inside the status transaction: the handler waits for the commit
    assert "for _attempt in range(6):" in main and "except ValueError:" in main
    assert "generate_payment_attestation" in main
    assert "SELECT id, attestation_url AS old_url" in main and "FOR UPDATE" in main
    assert '"attestation": "PAYMENT_ATTESTATION"' in main


def test_company_detail_exposes_attestation_availability():
    src = _src("modules/fiscal_services/services/bundle_workflow_service.py")
    assert '"attestation_available": row["license_status"] in SETTLED_LICENSE_STATUSES' in src


# ================================================================ migration

def test_migration_346_contents():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert re.search(r"'open', 'partial', 'paid', 'complete', 'overdue', 'suspended', 'closed'", sql)
    assert "'inspection_export', 'payment_attestation'" in sql
    assert "'license_paid', 'payment_released'" in sql
    for st in ("'PAID'", "'EXPIRED'", "'PAYMENT_FAILED'", "'CANCELLED'", "'REJECTED'", "'COMPLETED'"):
        assert st in sql.split("CREATE UNIQUE INDEX idx_sr_commercial_license_unique")[1].split(";")[0]
    assert "ADD COLUMN IF NOT EXISTS attestation_number" in sql
    assert "DROP TABLE IF EXISTS _m346_released" in sql  # re-runnable
    assert sql.strip().startswith("--") and "BEGIN;" in sql and sql.rstrip().endswith("COMMIT;")


def test_pdf_totals_count_processing_as_paid_and_waived_as_not_owed():
    from app.modules.fiscal_services.services.license_pdf_service import (
        TRANSLATIONS, LicensePDFService,
    )
    svc = object.__new__(LicensePDFService)
    rows = [
        {"amount": 100, "penalty_amount": 0, "status": "processing", "ministry_name": "M",
         "fee_type": "tesoro", "due_date": None},
        {"amount": 50, "penalty_amount": 0, "status": "completed", "ministry_name": "M",
         "fee_type": "tesoro", "due_date": None},
        {"amount": 30, "penalty_amount": 0, "status": "waived", "ministry_name": "M",
         "fee_type": "municipal", "due_date": None},
    ]
    (_groups, total, _pen, paid, _hp, fully_paid, _od, count) = (
        svc._group_obligations_by_ministry(rows, TRANSLATIONS["es"]))
    assert (total, paid, fully_paid, count) == (150, 150, True, 3)
