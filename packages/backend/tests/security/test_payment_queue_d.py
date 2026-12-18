"""
Phase D — shared counter queue for manual payments (2026-12-18, migration 345).

Before: each cash/check payment was pushed to one named agent; the citizen
walks into any counter, so the agent present did not see it. Validation ran
in two transactions (payment validated without audit/outbox possible), the
route re-marked bundle requests as paid, reject was not atomic, and
agent_workloads.current_assignments drifted (0 everywhere).
"""

import contextlib
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.modules.payments.services import payment_queue_service as q

APP = Path(__file__).resolve().parents[2] / "app"
MIGRATION = Path(__file__).resolve().parents[2] / "database" / "migrations" / "345_shared_payment_queue.sql"


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


ME = str(uuid4())
OTHER = str(uuid4())


def _caller(**kw):
    base = dict(profile_id=ME, entity_code="TESORO", location_id=str(uuid4()),
                is_main_office=False, is_supervisor=False, is_global=False)
    base.update(kw)
    return q.QueueCaller(**base)


class FakeConn:
    """asyncpg stand-in: routes by SQL substring, records SQL and the
    transaction outcome (commit / rollback)."""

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
    def _match(table, sql):
        for key, value in table.items():
            if key in sql:
                return value(sql) if callable(value) else value
        return None

    async def fetchrow(self, sql, *args):
        self.sql.append((sql, args, self.depth))
        return self._match(self.rows, sql)

    async def fetchval(self, sql, *args):
        self.sql.append((sql, args, self.depth))
        return self._match(self.vals, sql)

    async def fetch(self, sql, *args):
        self.sql.append((sql, args, self.depth))
        return self._match(self.fetches, sql) or []

    async def execute(self, sql, *args):
        self.sql.append((sql, args, self.depth))
        return "OK"


def run(coro):
    import asyncio
    return asyncio.run(coro)


# ------------------------------------------------------------ claim

def test_claim_is_one_conditional_update_with_scope_and_lease(monkeypatch):
    monkeypatch.setattr(q, "max_claims", lambda: 3)
    monkeypatch.setattr(q, "lease_minutes", lambda: 15)
    expires = datetime.now(timezone.utc) + timedelta(minutes=15)
    db = FakeConn(
        vals={"count(*) FROM service_payments": 0},
        rows={"UPDATE service_payments sp": {"claim_expires_at": expires,
                                             "workflow_status": "pending_agent_review",
                                             "previous_holder": None}},
    )
    out = run(q.claim(db, _caller(), str(uuid4()), user_id=str(uuid4())))
    assert out["claim_expires_at"] == expires.isoformat()
    update = next(s for s, _a, _d in db.sql if "UPDATE service_payments sp" in s)
    assert "claimed_by_agent_id IS NULL OR sp.claim_expires_at < NOW()" in update
    assert "sp.entity_code =" in update
    assert "workflow_status::text = ANY" in update
    assert "assigned_agent_id =" in update and "RETURNING" in update
    assert any("pg_advisory_xact_lock" in s for s, _a, _d in db.sql)
    assert any("payment_validation_audit" in s and "lock_for_review" in str(a) for s, a, _d in db.sql)
    assert db.tx_log == ["begin", "commit"]


def test_claim_limit(monkeypatch):
    monkeypatch.setattr(q, "max_claims", lambda: 3)
    db = FakeConn(vals={"count(*) FROM service_payments": 3})
    with pytest.raises(q.QueueClaimLimit):
        run(q.claim(db, _caller(), str(uuid4())))
    assert not any("UPDATE service_payments" in s for s, _a, _d in db.sql)


@pytest.mark.parametrize("row,exc", [
    (None, q.QueueNotFound),
    ({"entity_code": "AYUNTAMIENTO", "workflow_status": "pending_agent_review", "payment_method": "cash",
      "claimed_by_agent_id": None, "claim_expires_at": None}, q.QueueNotFound),
    ({"entity_code": "TESORO", "workflow_status": "pending_agent_review", "payment_method": "card",
      "claimed_by_agent_id": None, "claim_expires_at": None}, q.QueueNotFound),
    ({"entity_code": "TESORO", "workflow_status": "completed", "payment_method": "cash",
      "claimed_by_agent_id": None, "claim_expires_at": None}, q.QueueInvalidStatus),
    ({"entity_code": "TESORO", "workflow_status": "escalated_supervisor", "payment_method": "cash",
      "claimed_by_agent_id": None, "claim_expires_at": None}, q.QueueInvalidStatus),
    ({"entity_code": "TESORO", "workflow_status": "pending_agent_review", "payment_method": "cash",
      "claimed_by_agent_id": OTHER, "claim_expires_at": datetime.now(timezone.utc)}, q.QueueClaimedByOther),
])
def test_claim_failure_reasons(monkeypatch, row, exc):
    monkeypatch.setattr(q, "max_claims", lambda: 3)
    db = FakeConn(vals={"count(*) FROM service_payments": 0},
                  rows={"UPDATE service_payments sp": None, "FROM service_payments WHERE id": row})
    with pytest.raises(exc):
        run(q.claim(db, _caller(), str(uuid4())))


def test_garbage_payment_id_is_not_found():
    with pytest.raises(q.QueueNotFound):
        run(q.claim(FakeConn(), _caller(), "1; DROP TABLE x"))


def test_supervisor_statuses_include_escalated():
    assert "escalated_supervisor" in _caller(is_supervisor=True).statuses
    assert "escalated_supervisor" in _caller(is_global=True).statuses
    assert _caller().statuses == ("pending_agent_review",)


# ------------------------------------------------------------ next / renew / release

def test_next_uses_skip_locked_and_oldest_first(monkeypatch):
    monkeypatch.setattr(q, "max_claims", lambda: 3)
    db = FakeConn(vals={"count(*) FROM service_payments": 0}, rows={"FOR UPDATE SKIP LOCKED": None})
    assert run(q.claim_next(db, _caller(), site="all")) is None
    select = next(s for s, _a, _d in db.sql if "SKIP LOCKED" in s)
    assert "ORDER BY sp.created_at, sp.id" in select and "LIMIT 1" in select
    assert "claim_expires_at < NOW()" in select


def test_renew_only_live_holder():
    db = FakeConn(vals={"RETURNING claim_expires_at": None},
                  rows={"FROM service_payments WHERE id": {
                      "entity_code": "TESORO", "workflow_status": "pending_agent_review",
                      "payment_method": "cash", "claimed_by_agent_id": OTHER,
                      "claim_expires_at": datetime.now(timezone.utc)}})
    with pytest.raises(q.QueueClaimedByOther):
        run(q.renew(db, _caller(), str(uuid4())))
    renew_sql = next(s for s, _a, _d in db.sql if "RETURNING claim_expires_at" in s)
    assert "claimed_by_agent_id = $2::uuid AND claim_expires_at > NOW()" in renew_sql


def test_release_by_non_holder_agent_is_refused():
    db = FakeConn(rows={
        "UPDATE service_payments sp": None,
        "SELECT entity_code, claimed_by_agent_id": {
            "entity_code": "TESORO", "claimed_by_agent_id": OTHER,
            "claim_expires_at": datetime.now(timezone.utc)},
    })
    with pytest.raises(q.QueueClaimedByOther):
        run(q.release(db, _caller(), str(uuid4())))
    update = next(s for s, _a, _d in db.sql if "UPDATE service_payments sp" in s)
    assert "OR (sp.claimed_by_agent_id IS NOT NULL" not in update  # no force for agents


def test_supervisor_can_force_release_within_entity():
    db = FakeConn(rows={"UPDATE service_payments sp": {"workflow_status": "pending_agent_review"}})
    out = run(q.release(db, _caller(is_supervisor=True), str(uuid4())))
    assert out["released"] is True
    update = next(s for s, _a, _d in db.sql if "UPDATE service_payments sp" in s)
    assert "sp.entity_code =" in update and "claimed_by_agent_id = NULL" in update


# ------------------------------------------------------------ lookup / items

def test_forged_slip_qr_is_not_found_without_db(monkeypatch):
    from app.modules.payments.services import payment_slip_service

    monkeypatch.setattr(payment_slip_service, "parse_slip_qr", lambda payload: None)
    db = FakeConn()
    with pytest.raises(q.QueueNotFound) as e:
        run(q.lookup(db, _caller(), "FACILPAY|PAY-1|" + "0" * 24))
    assert str(e.value) == q.NOT_FOUND_DETAIL
    assert db.sql == []


def test_authentic_slip_qr_and_batch_reference_match(monkeypatch):
    from app.modules.payments.services import payment_slip_service

    monkeypatch.setattr(payment_slip_service, "parse_slip_qr", lambda payload: "pay-2026-1")
    row = {
        "id": uuid4(), "payment_reference": "PAY-2026-1", "total_amount": 5000, "currency": "XAF",
        "payment_method": "cash", "workflow_status": "pending_agent_review",
        "created_at": datetime.now(timezone.utc), "sla_target_date": None,
        "claimed_by_agent_id": None, "claim_expires_at": None,
        "treasury_location_id": None, "treasury_location_name": None, "payer_name": "Ana",
        "service_reference": "SRV-1", "workflow_code": "W", "batch_reference": None,
    }
    db = FakeConn(fetches={"UPPER(sp.payment_reference)": [row]})
    items = run(q.lookup(db, _caller(), "FACILPAY|PAY-2026-1|tok"))
    assert items[0]["payment_reference"] == "PAY-2026-1"
    sql, args, _ = db.sql[0]
    assert "UPPER(br.reference)" in sql and "PAY-2026-1" in args
    assert "sp.entity_code =" in sql


def test_unknown_reference_same_detail():
    with pytest.raises(q.QueueNotFound) as e:
        run(q.lookup(FakeConn(), _caller(), "PAY-NOPE"))
    assert str(e.value) == q.NOT_FOUND_DETAIL


def test_item_never_exposes_another_agent():
    now = datetime.now(timezone.utc)
    row = {
        "id": uuid4(), "payment_reference": "R", "total_amount": 1, "currency": "XAF",
        "payment_method": "cash", "workflow_status": "pending_agent_review", "created_at": now,
        "sla_target_date": None, "claimed_by_agent_id": OTHER,
        "claim_expires_at": now + timedelta(minutes=5), "treasury_location_id": None,
        "treasury_location_name": None, "payer_name": None, "service_reference": None,
        "workflow_code": None, "batch_reference": None,
    }
    item = q.to_item(row, _caller(), now)
    assert item["claimed_by_other"] is True and item["claimed_by_me"] is False
    assert OTHER not in str(item)
    expired = dict(row, claim_expires_at=now - timedelta(seconds=1))
    item = q.to_item(expired, _caller(), now)
    assert item["claimed_by_other"] is False and item["claim_expires_at"] is None


def test_site_resolution():
    db = FakeConn(vals={"FROM entity_locations el": None})
    assert run(q.resolve_site(db, _caller(is_main_office=True), "mine")) is None
    caller = _caller()
    assert run(q.resolve_site(db, caller, "mine")) == caller.location_id
    assert run(q.resolve_site(db, caller, "all")) is None
    with pytest.raises(q.QueueBadSite):
        run(q.resolve_site(db, caller, str(uuid4())))  # counter of another entity
    with pytest.raises(q.QueueBadSite):
        run(q.resolve_site(db, caller, "nope"))


def test_cursor_roundtrip_and_tamper():
    now = datetime.now(timezone.utc)
    pid = uuid4()
    assert q.decode_cursor(q.encode_cursor(now, pid)) == (now, pid)
    with pytest.raises(q.QueueBadSite):
        q.decode_cursor("not-a-cursor")


# ------------------------------------------------------------ counter rule

def _tctx(**kw):
    base = dict(profile_id=ME, entity_code="TESORO", is_supervisor=False, has_global_scope=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_counter_rule(monkeypatch):
    from app.modules.service_requests.api.admin_routes import _authorize_counter_action

    payment = {"id": uuid4(), "entity_code": "TESORO"}
    assert "escalated_supervisor" in run(_authorize_counter_action(FakeConn(), _tctx(is_supervisor=True), payment))
    assert "escalated_supervisor" in run(_authorize_counter_action(FakeConn(), _tctx(has_global_scope=True), payment))
    with pytest.raises(HTTPException) as e:
        run(_authorize_counter_action(FakeConn(vals={"claimed_by_agent_id": None}), _tctx(), payment))
    assert e.value.status_code == 409
    assert run(_authorize_counter_action(FakeConn(vals={"claimed_by_agent_id": 1}), _tctx(), payment)) == (
        "pending_agent_review",)
    with pytest.raises(HTTPException) as e:
        run(_authorize_counter_action(FakeConn(vals={"claimed_by_agent_id": 1}),
                                      _tctx(), {"id": uuid4(), "entity_code": "AYUNTAMIENTO"}))
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:  # supervisor of another entity
        run(_authorize_counter_action(FakeConn(), _tctx(is_supervisor=True),
                                      {"id": uuid4(), "entity_code": "AYUNTAMIENTO"}))
    assert e.value.status_code == 403


def test_routes_use_counter_rule_and_hooks():
    src = _src("modules/service_requests/api/admin_routes.py")
    for name, hook in (("async def validate_payment(", "in_tx=_post_validation"),
                       ("async def reject_payment(", "in_tx=_post_rejection")):
        body = src[src.index(name):]
        body = body[: body.index("\n@router.")]
        assert "await _authorize_counter_action(db, tctx, payment)" in body
        assert hook in body and "allowed_statuses=allowed_statuses" in body
        assert "_authorize_payment_action(tctx, payment)" not in body
    validate = src[src.index("async def validate_payment("):]
    validate = validate[: validate.index("\n@router.")]
    assert "SET payment_status = 'completed', paid_at = NOW()" not in validate  # bundle-split bug
    batch = src[src.index("async def validate_batch_payments("):]
    assert "claimed_by_agent_id = $2::uuid" in batch[: batch.index("\n@router.")]


def test_queue_routes_registered_with_permission():
    from app.modules.service_requests.api.admin_routes import router

    paths = {r.path: r for r in router.routes}
    for path in ("/treasury/queue", "/treasury/queue/lookup", "/treasury/queue/next",
                 "/treasury/queue/{payment_id}/claim", "/treasury/queue/{payment_id}/renew",
                 "/treasury/queue/{payment_id}/release"):
        full = f"/admin/service-requests{path}"
        route = paths.get(full) or paths.get(path)
        assert route is not None, path
        names = [getattr(d.call, "__qualname__", "") + repr(d.call) for d in route.dependant.dependencies]
        assert any("treasury.validate_payment" in n or "permission" in n for n in names), path


# ------------------------------------------------------------ atomic validation

def _payment(status="pending_agent_review"):
    return {"id": uuid4(), "workflow_status": status, "status": "pending",
            "service_request_id": uuid4(), "user_id": uuid4(), "batch_id": None}


def _processor_conn(updated=True, status="pending_agent_review"):
    row = {"paid_at": datetime.now(timezone.utc), "total_amount": 10, "currency": "XAF",
           "workflow_status": "completed"}
    return FakeConn(
        rows={"SELECT * FROM service_payments": _payment(status),
              "UPDATE service_payments": row if updated else None},
        vals={"SELECT user_id FROM agent_profiles": uuid4(),
              "SELECT workflow_code FROM service_requests": "W"},
    )


def test_in_tx_hook_runs_inside_the_validation_transaction(monkeypatch):
    from app.modules.payments.services.processors.manual_processor import manual_processor
    from app.modules.payments.services.receipt_service import receipt_service

    async def fake_receipt(*a, **k):
        return {"receipt_number": "REC-1", "receipt_url": None, "pdf_bytes": None}

    monkeypatch.setattr(receipt_service, "issue_receipt_for_validated_payment", fake_receipt)
    db = _processor_conn()
    seen = {}

    async def hook(conn, updated):
        seen["depth"] = conn.depth
        seen["updated"] = updated

    result = run(manual_processor.validate_payment(db, str(uuid4()), str(uuid4()), None, in_tx=hook))
    assert result.paid is True
    assert seen["depth"] >= 1 and seen["updated"]["workflow_status"] == "completed"
    update = next(s for s, _a, _d in db.sql if "UPDATE service_payments" in s)
    assert "claimed_by_agent_id = NULL" in update


def test_hook_failure_rolls_back_the_payment(monkeypatch):
    from app.modules.payments.services.processors.manual_processor import manual_processor
    from app.modules.payments.services.receipt_service import receipt_service

    issued = []

    async def fake_receipt(*a, **k):
        issued.append(1)

    monkeypatch.setattr(receipt_service, "issue_receipt_for_validated_payment", fake_receipt)
    db = _processor_conn()

    async def hook(conn, updated):
        raise RuntimeError("outbox down")

    result = run(manual_processor.validate_payment(db, str(uuid4()), str(uuid4()), None, in_tx=hook))
    assert result.paid is False
    assert "rollback" in db.tx_log and "commit" not in db.tx_log
    assert issued == []  # no receipt for a rolled-back validation


def test_reject_is_atomic_with_its_hook(monkeypatch):
    from app.modules.payments.services.processors.manual_processor import manual_processor

    db = _processor_conn()
    db.rows["UPDATE service_payments"] = {"workflow_status": "rejected_by_agent"}

    async def hook(conn, updated):
        raise RuntimeError("audit down")

    result = run(manual_processor.reject_payment(db, str(uuid4()), str(uuid4()), "x", in_tx=hook))
    assert result.paid is False and result.status.value != "failed"
    assert "rollback" in db.tx_log


def test_escalated_payment_needs_supervisor_statuses():
    from app.modules.payments.services.processors.manual_processor import manual_processor

    db = _processor_conn(status="escalated_supervisor")
    result = run(manual_processor.validate_payment(db, str(uuid4()), str(uuid4()), None))
    assert result.paid is False and "not pending" in (result.error or "")


# ------------------------------------------------------------ no push, no drift

def test_no_manual_workload_counter_writes_left():
    offenders = []
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"current_assignments\s*=\s*(GREATEST\(\s*current_assignments|GREATEST\(\s*0,\s*current_assignments|current_assignments\s*[+-])", text):
            offenders.append(str(path.relative_to(APP)))
    assert offenders == []


def test_manual_payments_are_not_pushed_to_a_named_agent():
    handler = _src("modules/payments/handlers/payment_assignment_handler.py")
    assert "auto_assign_item" not in handler and "AutoAssignmentService" not in handler
    assert "treasury_location_id" in handler
    bundle = _src("modules/fiscal_services/services/bundle_workflow_service.py")
    assert 'item_type="payment_validation"' not in bundle
    creation = _src("modules/payments/services/processors/manual_processor.py")
    assert "entity_code, treasury_location_id" in creation
    batch = _src("modules/batch_requests/services/batch_persist_service.py")
    assert "treasury_location_id = COALESCE(treasury_location_id" in batch


def test_sla_jobs_respect_and_clear_claims():
    sla = _src("modules/payments/services/payment_sla_service.py")
    assert sla.count("claimed_by_agent_id = NULL") == 2
    assert sla.count("(sp.claimed_by_agent_id IS NULL OR sp.claim_expires_at < NOW())") == 2
    assert "item_type = 'payment_validation'" in sla


def test_agent_reviewing_is_no_longer_counted_as_a_lock():
    for rel in ("modules/admin/api/monitoring_routes.py", "modules/service_requests/api/cron_routes.py",
                "modules/agents/repositories/workload_repository.py",
                "modules/service_requests/api/agent_routes.py",
                "modules/agents/services/admin_assistant_service.py"):
        assert "= 'agent_reviewing'" not in _src(rel), rel


def test_migration_345_shape():
    sql = MIGRATION.read_text(encoding="utf-8")
    for needle in (
        "ADD COLUMN IF NOT EXISTS treasury_location_id",
        "ADD COLUMN IF NOT EXISTS claimed_by_agent_id",
        "CHECK ((claimed_by_agent_id IS NULL) = (claim_expires_at IS NULL))",
        "CREATE INDEX IF NOT EXISTS idx_sp_counter_queue",
        "WHERE workflow_status IN ('pending_agent_review', 'escalated_supervisor')",
        "DROP TRIGGER IF EXISTS trg_assignments_refresh_workload",
        "AFTER INSERT OR DELETE OR UPDATE OF status, agent_profile_id ON assignments",
        "COALESCE(w.pending_declarations, 0) + COALESCE(w.in_progress_declarations, 0)",
    ):
        assert needle in sql, needle
    assert sql.strip().startswith("--") and "BEGIN;" in sql and sql.rstrip().endswith("COMMIT;")


def test_lease_settings_bounds():
    from app.config import Settings

    fields = Settings.model_fields
    lease = fields["TREASURY_CLAIM_LEASE_MINUTES"]
    assert lease.default == 15
    assert fields["TREASURY_MAX_ACTIVE_CLAIMS"].default == 3


# ------------------------------------------------------------ integration fixes

def test_queue_agent_can_view_queued_payment_but_not_holder():
    from types import SimpleNamespace
    from fastapi import HTTPException
    from app.modules.service_requests.api import admin_routes as ar

    agent = SimpleNamespace(has_global_scope=False, is_supervisor=False,
                            entity_code="TESORO", profile_id="me")
    queued = {"entity_code": "TESORO", "workflow_status": "pending_agent_review",
              "assigned_agent_id": "other"}
    ar._authorize_payment_view(agent, queued)  # no raise: listed in the queue
    for blocked in (
        {**queued, "entity_code": "AYUNTAMIENTO"},
        {**queued, "workflow_status": "completed"},
    ):
        with pytest.raises(HTTPException):
            ar._authorize_payment_view(agent, blocked)
    src = Path(ar.__file__).read_text(encoding="utf-8")
    assert "assigned_agent_name=None if hide_holder" in src


def test_queue_counts_include_whole_site_amount():
    from app.modules.payments.services import payment_queue_service as q
    src = Path(q.__file__).read_text(encoding="utf-8")
    assert "AS site_amount" in src and '"site_amount": float(' in src
