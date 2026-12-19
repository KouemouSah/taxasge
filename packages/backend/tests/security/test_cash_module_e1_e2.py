"""Phase E1/E2 — cash module: schema guarantees and flow integration.

No database: the migration is checked statically, the service with a
scripted fake connection, and the integration points by their source order
(the lock order and the "same transaction" rule are structural).
"""

import asyncio
import inspect
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.modules.inspections.services import collection_service, mission_service
from app.modules.inspections.services.field_scope import FIELD_ERROR_MESSAGES, to_http
from app.modules.payments.api import cash_routes
from app.modules.payments.services import cash_session_service as css
from app.modules.payments.services.cash_session_service import (
    CashBlockedError,
    CashConflictError,
    CashError,
    CashSessionService,
)
import importlib

manual_processor = importlib.import_module(
    "app.modules.payments.services.processors.manual_processor"
)

BACKEND = Path(__file__).resolve().parents[2]
MIGRATION = (BACKEND / "database/migrations/351_cash_module.sql").read_text(encoding="utf-8")


def run(coro):
    return asyncio.run(coro)


# ----------------------------------------------------------------- E1 schema

def test_one_open_session_per_agent_and_kind():
    assert re.search(
        r"CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_sessions_open\s+ON cash_sessions \(agent_id, kind\) WHERE status = 'open'",
        MIGRATION,
    )


def test_ledger_is_append_only_and_totals_by_trigger():
    assert "BEFORE UPDATE OR DELETE ON cash_session_payments" in MIGRATION
    assert "AFTER INSERT ON cash_session_payments" in MIGRATION
    assert "UNIQUE (payment_id, entry_type)" in MIGRATION
    assert "entry_type = 'reversal' AND amount <= 0" in MIGRATION


def test_segregation_of_duties_in_db():
    assert "CHECK (counted_by IS NULL OR counted_by <> agent_id)" in MIGRATION
    assert "CHECK (lifted_by <> agent_id)" in MIGRATION


def test_accounting_status_values():
    for v in ("pending_remittance", "remitted", "booked", "reversed"):
        assert f"'{v}'" in MIGRATION
    assert "accounting_status IS NULL" in MIGRATION  # non-cash payments


def test_validated_decisions_are_seeded_defaults():
    for code, value in (
        ("CASH_VARIANCE_TOLERANCE_XAF", "'0'"),
        ("CASH_MAX_UNREMITTED_HOURS_COUNTER", "'24'"),
        ("CASH_MAX_UNREMITTED_HOURS_FIELD", "'48'"),
        ("CASH_MAX_HELD_XAF", "'0'"),
    ):
        block = MIGRATION[MIGRATION.index(f"('{code}'"):]
        assert value in block[:600], code
    assert '{"default": 0, "by_location": {}}' in MIGRATION
    assert "TO CONFIRM by the Treasury" in MIGRATION


def test_permissions_and_grants():
    for p in ("cash_session.manage", "cash_remittance.validate",
              "cash_report.view", "cash_report.export"):
        assert f"'{p}'" in MIGRATION
    # derived from today's holders, never granted to citizens
    assert "'treasury.validate_payment', 'inspection.collect_payment'" in MIGRATION
    assert "'citizen'" not in MIGRATION and "'business'" not in MIGRATION


def test_registry_doc_type_and_idempotent_backfill():
    assert "'payment_attestation', 'cash_arqueo'" in MIGRATION
    assert MIGRATION.count("ON CONFLICT (session_number) DO NOTHING") == 2
    assert MIGRATION.count("ON CONFLICT (payment_id, entry_type) DO NOTHING") == 2
    assert "is_historical" in MIGRATION and "'booked'" in MIGRATION


# ------------------------------------------------------------- fake conn

class FakeConn:
    """Scripted asyncpg stand-in: answers by SQL fragment, records calls."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.calls = []

    def _answer(self, sql, kind):
        flat = " ".join(sql.split())
        self.calls.append((kind, flat))
        for frag, ans in self.answers.items():
            if frag in flat:
                return ans(sql) if callable(ans) else ans
        return None

    async def fetch(self, sql, *a):
        return self._answer(sql, "fetch") or []

    async def fetchrow(self, sql, *a):
        return self._answer(sql, "fetchrow")

    async def fetchval(self, sql, *a):
        return self._answer(sql, "fetchval")

    async def execute(self, sql, *a):
        self._answer(sql, "execute")
        return "OK"

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self):
                conn.calls.append(("tx", "begin"))

            async def __aexit__(self, *exc):
                conn.calls.append(("tx", "end"))
                return False

        return _Tx()

    def sql(self):
        return [s for _, s in self.calls]


def _rules(**over):
    base = {
        "CASH_MAX_UNREMITTED_HOURS_COUNTER": "24",
        "CASH_MAX_UNREMITTED_HOURS_FIELD": "48",
        "CASH_MAX_HELD_XAF": "0",
        "CASH_OPENING_FLOAT_XAF": '{"default": 0, "by_location": {}}',
    }
    base.update(over)
    return [{"rule_code": k, "rule_value": v} for k, v in base.items()]


def _block_row(overdue=None, held=0, lifted=None):
    return {"overdue_since": overdue, "held": Decimal(held), "lifted_until": lifted}


# ------------------------------------------------------------ settings

def test_settings_and_default_float_per_site():
    loc = uuid4()
    conn = FakeConn({"FROM system_rules": _rules(
        CASH_OPENING_FLOAT_XAF='{"default": 1000, "by_location": {"%s": 25000}}' % loc,
    )})
    cfg = run(CashSessionService.settings(conn))
    assert cfg["max_hours"] == {"counter": 24.0, "field": 48.0}
    assert CashSessionService.default_float(cfg, loc) == Decimal("25000")
    assert CashSessionService.default_float(cfg, uuid4()) == Decimal("1000")
    assert CashSessionService.default_float(cfg, None) == Decimal("1000")


# ------------------------------------------------------------ blocking

def test_overdue_session_blocks():
    conn = FakeConn({"FROM system_rules": _rules(),
                     "AS overdue_since": _block_row(overdue=datetime.now(timezone.utc))})
    st = run(CashSessionService.block_status(conn, uuid4(), "counter"))
    assert st["blocked"] and st["reason"] == "CASH_BLOCKED_UNREMITTED"
    with pytest.raises(CashBlockedError) as e:
        run(CashSessionService.assert_not_blocked(conn, uuid4(), "counter"))
    assert e.value.status_code == 423


def test_ceiling_blocks_only_when_set():
    off = FakeConn({"FROM system_rules": _rules(), "AS overdue_since": _block_row(held=900000)})
    assert not run(CashSessionService.block_status(off, uuid4(), "counter"))["blocked"]
    on = FakeConn({"FROM system_rules": _rules(CASH_MAX_HELD_XAF="500000"),
                   "AS overdue_since": _block_row(held=500000)})
    st = run(CashSessionService.block_status(on, uuid4(), "counter"))
    assert st["blocked"] and st["reason"] == "CASH_BLOCKED_CEILING"


def test_active_lift_unblocks():
    conn = FakeConn({"FROM system_rules": _rules(),
                     "AS overdue_since": _block_row(overdue=datetime.now(timezone.utc),
                                                    lifted=datetime.now(timezone.utc))})
    st = run(CashSessionService.block_status(conn, uuid4(), "field"))
    assert st["reason"] == "CASH_BLOCKED_UNREMITTED" and not st["blocked"]


def test_block_query_ignores_historical_and_handed_over_sessions():
    src = inspect.getsource(CashSessionService.block_status)
    assert "NOT is_historical" in src
    assert css.UNREMITTED_STATUSES == ("open", "closed")


# ------------------------------------------------------------ acquire

def test_field_refuses_cheques():
    with pytest.raises(CashError) as e:
        run(CashSessionService.acquire_session(FakeConn(), uuid4(), "field", method="check"))
    assert e.value.code == "CASH_FIELD_CHECK_FORBIDDEN"


def test_blocked_agent_gets_no_session():
    conn = FakeConn({"FROM system_rules": _rules(),
                     "AS overdue_since": _block_row(overdue=datetime.now(timezone.utc))})
    with pytest.raises(CashBlockedError):
        run(CashSessionService.acquire_session(conn, uuid4(), "counter"))
    assert not any("INSERT INTO cash_sessions" in s for s in conn.sql())


def test_existing_open_session_is_reused_and_locked():
    sess = {"id": uuid4(), "status": "open", "kind": "counter"}
    conn = FakeConn({"FROM system_rules": _rules(), "AS overdue_since": _block_row(),
                     "status = 'open' FOR UPDATE": sess})
    assert run(CashSessionService.acquire_session(conn, uuid4(), "counter")) is sess
    assert not any("pg_advisory_xact_lock" in s for s in conn.sql())


def test_auto_open_serialized_by_advisory_lock_then_rechecked():
    created = {"id": uuid4(), "status": "open", "kind": "field"}
    conn = FakeConn({"FROM system_rules": _rules(), "AS overdue_since": _block_row(),
                     "INSERT INTO cash_sessions": created, "Africa/Malabo": datetime.now().date()})
    out = run(CashSessionService.acquire_session(conn, uuid4(), "field", entity_code="AYUNTAMIENTO"))
    assert out is created
    sql = conn.sql()
    lock = next(i for i, s in enumerate(sql) if "pg_advisory_xact_lock" in s)
    reads = [i for i, s in enumerate(sql) if "status = 'open' FOR UPDATE" in s]
    insert = next(i for i, s in enumerate(sql) if "INSERT INTO cash_sessions" in s)
    assert reads[0] < lock < reads[1] < insert


# ------------------------------------------------------------ attach / ledger

def test_attach_requires_open_session_and_sets_accounting():
    with pytest.raises(CashConflictError):
        run(CashSessionService.attach_payment(FakeConn(), {"id": uuid4(), "status": "closed", "kind": "counter"},
                                              uuid4(), "cash", Decimal("100")))
    conn = FakeConn()
    run(CashSessionService.attach_payment(conn, {"id": uuid4(), "status": "open", "kind": "counter"},
                                          uuid4(), "check", Decimal("100")))
    sql = conn.sql()
    assert any("ON CONFLICT (payment_id, entry_type) DO NOTHING" in s for s in sql)
    assert any("accounting_status = 'pending_remittance'" in s and "accounting_status IS NULL" in s for s in sql)


def test_reversal_needs_reason_and_never_edits_the_ledger():
    with pytest.raises(CashError) as e:
        run(CashSessionService.reverse_payment(FakeConn(), uuid4(), uuid4(), "short"))
    assert e.value.code == "REASON_REQUIRED"
    src = inspect.getsource(CashSessionService.reverse_payment)
    assert "'reversal'" in src and "UPDATE cash_session_payments" not in src
    assert "DELETE" not in src


def test_reversal_refused_twice():
    line = {"session_id": uuid4(), "agent_id": uuid4(), "kind": "counter", "method": "cash",
            "amount": Decimal("100"), "session_status": "open", "entity_code": "TESORO",
            "treasury_location_id": None}
    conn = FakeConn({"WHERE l.payment_id = $1 AND l.entry_type = 'collection'": line,
                     "entry_type = 'reversal'": 1})
    with pytest.raises(CashConflictError) as e:
        run(CashSessionService.reverse_payment(conn, uuid4(), uuid4(), "duplicate keyed payment"))
    assert e.value.code == "CASH_ALREADY_REVERSED"


# ------------------------------------------------------------ block lift

def test_lift_rules():
    a = uuid4()
    with pytest.raises(CashError) as e:
        run(CashSessionService.lift_block(FakeConn(), a, a, "counter", "a valid long reason"))
    assert e.value.code == "CASH_SELF_LIFT" and e.value.status_code == 403
    with pytest.raises(CashError) as e:
        run(CashSessionService.lift_block(FakeConn(), uuid4(), a, "counter", "short"))
    assert e.value.code == "REASON_REQUIRED"
    # outside the supervisor's entity/site
    conn = FakeConn({"FROM users u JOIN roles r": "supervisor_tesoro"})
    with pytest.raises(CashError) as e:
        run(CashSessionService.lift_block(conn, uuid4(), a, "counter", "agent stuck, remits tonight"))
    assert e.value.code == "CASH_OUT_OF_SCOPE"


def test_lift_refused_when_not_blocked_and_time_boxed():
    conn = FakeConn({"FROM users u JOIN roles r": "admin", "FROM system_rules": _rules(),
                     "AS overdue_since": _block_row()})
    with pytest.raises(CashConflictError) as e:
        run(CashSessionService.lift_block(conn, uuid4(), uuid4(), "counter", "nothing to lift here"))
    assert e.value.code == "CASH_NOT_BLOCKED"
    assert "min(duration, 24.0)" in inspect.getsource(CashSessionService.lift_block)


def test_supervisor_scope_query_matches_entity_and_site():
    src = inspect.getsource(CashSessionService.assert_supervisor_scope)
    assert "sup.entity_id = ag.entity_id" in src
    assert "sup.entity_location_id = ag.entity_location_id" in src
    assert "is_main_office" in src and "sup.is_supervisor" in src


# ------------------------------------------------------- flow integration

def test_counter_validation_locks_session_before_payment_same_tx():
    src = inspect.getsource(manual_processor.ManualValidationProcessor.validate_payment)
    tx = src.index("async with db.transaction():")
    acquire = src.index("CashSessionService.acquire_session(")
    update = src.index("update_query,")
    attach = src.index("CashSessionService.attach_payment(")
    receipt = src.index("issue_receipt_for_validated_payment")
    assert tx < acquire < update < attach < receipt
    assert '"counter"' in src[acquire:acquire + 200]


def test_counter_cash_refusal_is_coded_and_mapped_to_http():
    src = inspect.getsource(manual_processor.ManualValidationProcessor.validate_payment)
    assert "except CashError as e:" in src and "error_code=e.code" in src
    from app.modules.service_requests.api import admin_routes
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        admin_routes._raise_if_concurrent(SimpleNamespace(error_code="CASH_BLOCKED_UNREMITTED"))
    assert e.value.status_code == 423
    assert e.value.detail["error_code"] == "CASH_BLOCKED_UNREMITTED"
    assert {"message_es", "message_fr", "message_en"} <= set(e.value.detail)


def test_field_collection_takes_session_after_inspection_lock_before_insert():
    src = inspect.getsource(collection_service.CollectionService.collect_field_payment)
    insp_lock = src.index("WHERE id = $1 FOR UPDATE")
    acquire = src.index("CashSessionService.acquire_session(")
    insert = src.index("INSERT INTO service_payments")
    attach = src.index("CashSessionService.attach_payment(")
    assert insp_lock < acquire < insert < attach
    assert '"field"' in src[acquire:acquire + 120]


def test_mission_completion_blocked_by_unremitted_cash_even_forced():
    src = inspect.getsource(mission_service.MissionService.complete_mission)
    pending = src.index("pending_cash = await pending_field_cash_for_mission")
    raise_at = src.index('"MISSION_FIELD_CASH_UNREMITTED"')
    complete = src.index("MissionRepository.complete_mission(")
    assert pending < raise_at < complete
    assert "force" not in src[pending:raise_at]
    sql = mission_service._PENDING_FIELD_CASH_SQL
    assert "accounting_status IN ('pending_remittance', 'remitted')" in sql


def test_field_cash_is_booked_by_the_session_count():
    # E3: the per-payment field reconciliation is replaced by the drawer
    # count; booking the drawer books its payments.
    from app.modules.payments.services.cash_remittance_service import CashRemittanceService
    src = inspect.getsource(CashRemittanceService._book)
    assert "accounting_status = 'booked'" in src and "_complete_field_payments" in src


# ------------------------------------------------------------ API + i18n

def test_routes_permissions():
    perms = {}
    for route in cash_routes.router.routes:
        deps = [d.call for d in route.dependant.dependencies]
        names = [getattr(c, "__qualname__", "") for c in deps]
        perms[route.path] = names
    src = inspect.getsource(cash_routes)
    # E1/E2: current/open/close; E3: remit + remit-qr
    assert src.count('permission_required("cash_session.manage")') == 5
    # E1/E2: lift; E3: queue, lookup, count, resolve
    assert src.count('permission_required("cash_remittance.validate")') == 5
    assert {
        "/treasury/cash/sessions/current", "/treasury/cash/sessions/open",
        "/treasury/cash/sessions/close", "/treasury/cash/blocks/{agent_id}/lift",
    } <= set(perms)


def test_request_models_reject_bad_input():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        cash_routes.OpenSessionRequest(kind="drawer")
    with pytest.raises(ValidationError):
        cash_routes.OpenSessionRequest(opening_float=Decimal("-1"))
    with pytest.raises(ValidationError):
        cash_routes.LiftBlockRequest(reason="short")
    with pytest.raises(ValidationError):
        cash_routes.LiftBlockRequest(reason="a long enough reason", hours=48)


def test_every_cash_code_is_trilingual():
    codes = [c for c in FIELD_ERROR_MESSAGES if c.startswith("CASH_")] + ["MISSION_FIELD_CASH_UNREMITTED"]
    assert len(codes) >= 12
    for code in codes:
        es, fr, en = FIELD_ERROR_MESSAGES[code]
        assert es and fr and en and len({es, fr, en}) == 3, code
    detail = to_http(CashBlockedError("CASH_BLOCKED_CEILING"), "fr").detail
    assert detail["error_code"] == "CASH_BLOCKED_CEILING" and "plafond" in detail["detail"]
