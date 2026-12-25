"""
Phase F3.2 — batch payment debts (2026-12-21).

  1. Electronic batch failure / cancellation / expiry: one transaction, batch
     locked, open payments failed / cancelled, batch PAYMENT_FAILED; replays
     are no-ops; an unreachable provider never cancels.
  2. Poll: one provider call per batch reference (sweep + throttled citizen
     refresh), applied through process_event (shared with the webhooks).
  3. Retry: POST /batch-requests/{id}/retry-payment (owner, PAYMENT_FAILED).
  4. Success side effects: one receipt per payment, one PAYMENT_COMPLETED.
  5. Cash batch: every sibling lands in the agent's drawer (exact total),
     fan-out atomic with the validation, agent PROFILE id stored.
  6. Free batch: no method, no payment rows, requests SUBMITTED.
  7. GET /batch-requests/{id}/payment-status.

No network, no database: fake connections record SQL.
"""

from __future__ import annotations

import asyncio
import os
import contextlib
import importlib
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.modules.batch_requests.api import batch_routes as br
from app.modules.batch_requests.models.batch_request import BatchStatus
from app.modules.batch_requests.services.batch_persist_service import (
    BatchPersistError,
    BatchPersistService,
)
from app.modules.payments.services import gateway_reconciliation_service as grs
from app.modules.payments.services.connectors import routing
from app.modules.payments.services.gateway_reconciliation_service import (
    GatewayEvent,
    GatewayReconciliationService as GRS,
)
from app.modules.payments.services.gateways.base import GatewayStatusResponse
from app.modules.payments.services.processors.registry import PaymentProcessorRegistry

BACKEND = Path(__file__).resolve().parents[2]
# Modules (the package __init__ re-exports same-named singletons).
bps_mod = importlib.import_module("app.modules.batch_requests.services.batch_persist_service")
bss_mod = importlib.import_module("app.modules.batch_requests.services.batch_session_service")
mp_mod = importlib.import_module("app.modules.payments.services.processors.manual_processor")


def run(coro):
    return asyncio.run(coro)


class FakeConn:
    """asyncpg stand-in routing by SQL substring; records SQL + tx log."""

    def __init__(self, rows=None, vals=None, fetches=None, executes=None):
        self.rows = rows or {}
        self.vals = vals or {}
        self.fetches = fetches or {}
        self.executes = executes or {}
        self.sql = []
        self.tx_log = []

    @contextlib.asynccontextmanager
    async def _tx(self):
        self.tx_log.append("begin")
        try:
            yield self
        except BaseException:
            self.tx_log.append("rollback")
            raise
        else:
            self.tx_log.append("commit")

    def transaction(self, **_kw):
        return self._tx()

    @staticmethod
    def _match(table, sql, args):
        for key, value in table.items():
            if key in sql:
                return value(sql, args) if callable(value) else value
        return None

    async def fetchrow(self, sql, *args):
        self.sql.append(("fetchrow", sql, args))
        return self._match(self.rows, sql, args)

    async def fetchval(self, sql, *args):
        self.sql.append(("fetchval", sql, args))
        return self._match(self.vals, sql, args)

    async def fetch(self, sql, *args):
        self.sql.append(("fetch", sql, args))
        return self._match(self.fetches, sql, args) or []

    async def execute(self, sql, *args):
        self.sql.append(("execute", sql, args))
        return self._match(self.executes, sql, args) or "UPDATE 1"

    def has(self, needle, kind=None):
        return any(needle in s and (kind is None or k == kind) for k, s, _a in self.sql)

    def args_of(self, needle):
        return [a for _k, s, a in self.sql if needle in s]

    def index_of(self, needle):
        return next(i for i, (_k, s, _a) in enumerate(self.sql) if needle in s)


BATCH_ID = uuid4()
OWNER = uuid4()


def _batch(status="PAYMENT_PENDING", **over):
    row = {"id": BATCH_ID, "reference": "LOT-2026-00042", "status": status,
           "total_amount": Decimal("30000"), "currency": "XAF",
           "submitted_by": OWNER, "workflow_code": "PASAPORTE",
           "gateway_transaction_id": "prov-123", "gateway_reference": "BATCH-20261221-ABCD1234"}
    row.update(over)
    return row


def _event_conn(batch, event_id=None):
    """Connection for process_event on a batch reference (no single payment)."""
    return FakeConn(
        vals={"INSERT INTO payment_gateway_events": event_id or uuid4(),
              "WHERE payment_reference = $1": None},
        rows={"FROM batch_requests": batch},
        executes={"UPDATE service_payments": "UPDATE 3"},
    )


def _ev(status, source="webhook", amount="30000"):
    return GatewayEvent(provider="MUNI_DINERO", provider_reference="prov-123", status=status,
                        source=source, merchant_reference="BATCH-20261221-ABCD1234",
                        amount=Decimal(amount) if amount else None, currency="XAF")


@pytest.fixture
def effects(monkeypatch):
    """Post-commit side effects recorded instead of run."""
    state = {"batch": [], "alerts": []}

    async def batch_effects(_cls, conn, data):
        state["batch"].append(data)
        state["tx"] = list(conn.tx_log)

    async def alert(conn, data):
        state["alerts"].append(data)
        return 1
    monkeypatch.setattr(GRS, "batch_completion_side_effects", classmethod(batch_effects))
    monkeypatch.setattr(GRS, "alert_review", staticmethod(alert))
    return state


# ======================================================== 1. failure / replay
class TestBatchFailure:
    @pytest.mark.parametrize("status,payment_status", [("failed", "failed"), ("cancelled", "cancelled")])
    def test_failure_webhook_releases_the_batch(self, effects, status, payment_status):
        conn = _event_conn(_batch())
        out = run(GRS.process_event(conn, _ev(status)))
        assert out.outcome == "released" and "payments_released=3" in out.detail
        # batch locked FOR UPDATE, matched by provider id OR merchant reference
        sel = next(s for _k, s, _a in conn.sql if "FROM batch_requests" in s)
        assert "FOR UPDATE" in sel and "OR gateway_reference = ANY($1::text[])" in sel
        upd = conn.args_of("SET status = $2::payment_status_enum")
        assert upd == [(BATCH_ID, payment_status)]
        rel = next(s for _k, s, _a in conn.sql if "SET status = 'PAYMENT_FAILED'" in s)
        assert "AND status = 'PAYMENT_PENDING'" in rel
        # one transaction: lock → release → event outcome, then commit
        assert conn.index_of("FROM batch_requests") < conn.index_of("PAYMENT_FAILED")
        assert conn.tx_log[0] == "begin" and conn.tx_log[-1] == "commit"
        # requests untouched, like a single failed payment
        assert not conn.has("UPDATE service_requests")

    def test_redelivered_event_is_a_noop(self, effects):
        conn = FakeConn(vals={"INSERT INTO payment_gateway_events": None},
                        rows={"FROM payment_gateway_events": {"id": uuid4(), "service_payment_id": None,
                                                              "bank_transaction_id": None}})
        out = run(GRS.process_event(conn, _ev("failed")))
        assert out.duplicate and not conn.has("PAYMENT_FAILED")

    @pytest.mark.parametrize("status", ["PAYMENT_FAILED", "PAID"])
    def test_failure_on_a_closed_batch_changes_nothing(self, effects, status):
        conn = _event_conn(_batch(status=status))
        out = run(GRS.process_event(conn, _ev("cancelled", source="poll")))
        assert out.outcome == "ignored" and status in out.detail
        assert not conn.has("UPDATE service_payments") and not conn.has("SET status = 'PAYMENT_FAILED'")

    def test_pending_event_only_touches_the_check_time(self, effects):
        conn = _event_conn(_batch())
        out = run(GRS.process_event(conn, _ev("pending", amount=None)))
        assert out.outcome == "ignored" and conn.has("SET gateway_checked_at = NOW()")
        assert not conn.has("PAYMENT_FAILED")

    def test_money_after_failure_is_reviewed_not_applied(self, effects, monkeypatch):
        async def fan(*a, **k):
            raise AssertionError("never completed after failure")
        monkeypatch.setattr(BatchPersistService, "fan_out_batch_completion", staticmethod(fan))
        conn = _event_conn(_batch(status="PAYMENT_FAILED"))
        out = run(GRS.process_event(conn, _ev("succeeded")))
        assert (out.outcome, out.review_reason) == ("review", "late_payment")
        assert effects["alerts"]

    def test_unknown_failed_reference_is_ignored(self, effects):
        conn = _event_conn(None)
        assert run(GRS.process_event(conn, _ev("failed"))).outcome == "ignored"

    def test_failure_matched_by_merchant_reference_only_never_releases(self, effects):
        """Security review: only the awaited provider transaction releases a
        batch (another attempt's failure carrying the merchant ref does not)."""
        conn = _event_conn(_batch(gateway_transaction_id="prov-NEW"))
        out = run(GRS.process_event(conn, _ev("failed")))
        assert out.outcome == "ignored" and "transaction_mismatch" in out.detail
        assert not conn.has("UPDATE service_payments") and not conn.has("PAYMENT_FAILED")

    def test_second_success_on_a_paid_batch_is_reviewed_not_dropped(self, effects, monkeypatch):
        """Security review: a DIFFERENT successful transaction for a paid
        batch is a double payment -> review + alert (refund decision)."""
        async def fan(*a, **k):
            raise AssertionError("a paid batch is never completed twice")
        monkeypatch.setattr(BatchPersistService, "fan_out_batch_completion", staticmethod(fan))
        conn = _event_conn(_batch(status="PAID", gateway_transaction_id="prov-OLD"))
        out = run(GRS.process_event(conn, _ev("succeeded")))
        assert (out.outcome, out.review_reason) == ("review", "duplicate_payment")
        assert effects["alerts"]

    @pytest.mark.parametrize("source,outcome", [("poll", "ignored"), ("webhook", "linked")])
    def test_same_transaction_seen_again_on_a_paid_batch(self, effects, monkeypatch, source, outcome):
        async def fan(*a, **k):
            raise AssertionError("a paid batch is never completed twice")
        monkeypatch.setattr(BatchPersistService, "fan_out_batch_completion", staticmethod(fan))
        conn = _event_conn(_batch(status="PAID"))
        conn.vals["INSERT INTO bank_transactions"] = uuid4()
        out = run(GRS.process_event(conn, _ev("succeeded", source=source)))
        assert out.outcome == outcome and out.review_reason is None
        assert conn.has("INSERT INTO bank_transactions") == (source == "webhook")
        assert not effects["alerts"]

    def test_duplicate_payment_reason_is_allowed_by_the_database(self):
        sql = open(os.path.join(os.path.dirname(__file__), "..", "..", "database", "migrations",
                                "363_reversements.sql"), encoding="utf-8").read()
        assert "'late_payment', 'unmatched', 'duplicate_payment'" in sql
        assert "duplicate_payment" in grs.REVIEW_REASONS and "duplicate_payment" in grs.REVIEW_REASON_LABELS_ES


# ======================================================== 2. success + effects
class TestBatchSuccess:
    def test_success_completes_open_payments_and_runs_effects_after_commit(self, effects, monkeypatch):
        p1, p2 = uuid4(), uuid4()
        calls = []

        async def fan(db, batch_id, paid_at, agent_profile_id=None):
            calls.append(batch_id)
            return {"payments_updated": 2, "requests_updated": 2,
                    "payments": [{"id": p1}, {"id": p2}]}
        monkeypatch.setattr(BatchPersistService, "fan_out_batch_completion", staticmethod(fan))
        conn = _event_conn(_batch())
        out = run(GRS.process_event(conn, _ev("succeeded")))
        assert out.outcome == "batch_completed" and calls == [BATCH_ID]
        assert effects["batch"][0]["payment_ids"] == [p1, p2]
        assert effects["batch"][0]["batch_reference"] == "LOT-2026-00042"
        assert effects["tx"][-1] == "commit"          # after commit, never inside

    def test_one_receipt_per_payment_and_one_event(self, monkeypatch):
        from app.core.events import EventBus
        p1 = {"id": uuid4(), "user_id": OWNER, "total_amount": Decimal("10000"), "currency": "XAF",
              "payment_method": "mobile_money", "service_request_id": uuid4()}
        p2 = {**p1, "id": uuid4(), "total_amount": Decimal("20000"), "service_request_id": uuid4()}
        rows = {p1["id"]: p1, p2["id"]: p2}
        receipts, events = [], []

        async def receipt(conn, payment, user):
            receipts.append(payment["id"])
            return "REC-1", None

        async def publish(event_type, payload):
            events.append(payload)
        monkeypatch.setattr(GRS, "_issue_receipt", staticmethod(receipt))
        monkeypatch.setattr(EventBus, "publish", staticmethod(publish))
        conn = FakeConn(rows={"FROM service_payments WHERE id": lambda s, a: rows[a[0]],
                              "FROM users": {"email": "a@b.gq", "phone": None, "preferred_language": "fr"}})
        run(GRS.batch_completion_side_effects(conn, {
            "batch_id": BATCH_ID, "batch_reference": "LOT-2026-00042",
            "payment_ids": [p1["id"], p2["id"]], "paid_at": datetime.now(timezone.utc)}))
        assert receipts == [p1["id"], p2["id"]]
        assert len(events) == 1
        ev = events[0]
        assert ev["amount"] == 30000.0 and ev["batch_reference"] == "LOT-2026-00042"
        assert ev["service_request_id"] is None and ev["items_count"] == 2
        assert ev["preferred_language"] == "fr"

    def test_fan_out_completes_only_open_rows_with_agent_profile(self):
        sib = {"id": uuid4(), "total_amount": Decimal("5000"), "payment_method": "cash"}
        conn = FakeConn(fetches={"RETURNING id, total_amount": [sib]},
                        executes={"UPDATE service_requests": "UPDATE 1"})
        agent = str(uuid4())
        res = run(BatchPersistService.fan_out_batch_completion(conn, BATCH_ID, datetime.now(timezone.utc), agent))
        upd = next((s, a) for _k, s, a in conn.sql if "RETURNING id, total_amount" in s)
        assert "status IN ('pending', 'processing')" in upd[0]
        assert upd[1][2] == agent                    # profile id, never resolved to a user id
        assert not conn.has("FROM agent_profiles")
        assert res["payments"] == [sib] and res["payments_updated"] == 1


# ======================================================== 3. poll / sweep / expiry
class _Gw:
    bank_code = "MUNI_DINERO"

    def __init__(self, status="pending", error=None, raises=False, amount="30000"):
        self.status, self.error, self.raises, self.amount = status, error, raises, amount
        self.verified, self.cancelled = [], []

    async def verify_payment(self, ref):
        self.verified.append(ref)
        if self.raises:
            raise TimeoutError("network")
        return GatewayStatusResponse(external_id=ref, status=self.status, error=self.error,
                                     amount=Decimal(self.amount) if self.amount else None)

    async def cancel_payment(self, ref, reason=""):
        self.cancelled.append((ref, reason))
        return True


def _poll_conn(push_expired=False, abandoned=False, is_push=False):
    return FakeConn(
        rows={"BOOL_OR(sp.gateway_flow = 'push_request') AS is_push": {
                  "id": BATCH_ID, "gateway_transaction_id": "prov-123",
                  "gateway_reference": "BATCH-20261221-ABCD1234", "gateway_provider": "MUNI_DINERO",
                  "is_push": is_push or push_expired, "push_expired": push_expired, "abandoned": abandoned},
              "AND status = 'PAYMENT_PENDING' FOR UPDATE": {"id": BATCH_ID}},
        executes={"UPDATE service_payments": "UPDATE 3"},
    )


@pytest.fixture
def provider(monkeypatch):
    state = {"gw": _Gw(), "codes": []}

    async def proc_for(conn, code, registry):
        state["codes"].append(code)
        return None if state["gw"] is None else SimpleNamespace(gateway=state["gw"])
    monkeypatch.setattr(routing, "processor_for_payment", proc_for)
    return state


class TestBatchPoll:
    def test_one_provider_call_per_batch_with_the_opening_provider(self, provider, effects):
        conn = _poll_conn()
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object())) == "pending"
        assert provider["gw"].verified == ["prov-123"] and provider["codes"] == ["MUNI_DINERO"]
        assert conn.has("SET gateway_checked_at = NOW()") and not conn.has("PAYMENT_FAILED")

    def test_poll_success_completes_through_process_event(self, provider, effects, monkeypatch):
        provider["gw"] = _Gw(status="SUCCESSFUL")
        seen = []

        async def fan(db, batch_id, paid_at, agent_profile_id=None):
            seen.append(batch_id)
            return {"payments": []}
        monkeypatch.setattr(BatchPersistService, "fan_out_batch_completion", staticmethod(fan))
        conn = _poll_conn()
        conn.vals["INSERT INTO payment_gateway_events"] = uuid4()
        conn.rows["FROM batch_requests\n            WHERE gateway_transaction_id"] = _batch()
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object())) == "batch_completed"
        assert seen == [BATCH_ID]
        ins = conn.args_of("INSERT INTO payment_gateway_events")[0]
        assert ins[3] == "poll"                     # source: poll, no bank ledger line
        assert not conn.has("INSERT INTO bank_transactions")

    def test_poll_failure_releases_the_batch(self, provider, effects):
        provider["gw"] = _Gw(status="FAILED")
        conn = _poll_conn()
        conn.vals["INSERT INTO payment_gateway_events"] = uuid4()
        conn.rows["FROM batch_requests\n            WHERE gateway_transaction_id"] = _batch()
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object())) == "released"
        assert conn.has("SET status = 'PAYMENT_FAILED'")

    @pytest.mark.parametrize("gw", [_Gw(error="timeout"), _Gw(raises=True), None])
    def test_unreachable_provider_never_cancels(self, provider, effects, gw):
        provider["gw"] = gw
        conn = _poll_conn(push_expired=True, abandoned=True)
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object(), sweep=True)) == "unverified"
        assert not conn.has("PAYMENT_FAILED") and not conn.has("payment_status_enum")
        if gw is not None:
            assert not gw.cancelled

    def test_unknown_status_never_cancels(self, provider, effects):
        provider["gw"] = _Gw(status="weird")
        conn = _poll_conn(abandoned=True)
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object(), sweep=True)) == "pending"
        assert not conn.has("PAYMENT_FAILED")

    def test_sweep_cancels_an_abandoned_checkout_with_the_provider(self, provider, effects):
        conn = _poll_conn(abandoned=True)
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object(), sweep=True)) == "expired"
        assert provider["gw"].cancelled == [("prov-123", "abandoned_checkout")]
        assert conn.args_of("SET status = $2::payment_status_enum") == [(BATCH_ID, "cancelled")]
        assert "begin" in conn.tx_log and conn.has("SET LOCAL lock_timeout = '3s'")

    def test_citizen_refresh_never_expires_an_abandoned_checkout(self, provider, effects):
        conn = _poll_conn(abandoned=True)
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object())) == "pending"
        assert not provider["gw"].cancelled and not conn.has("PAYMENT_FAILED")

    def test_expired_phone_request_is_cancelled_without_provider_cancel(self, provider, effects):
        conn = _poll_conn(push_expired=True)
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object())) == "expired"
        assert not provider["gw"].cancelled
        assert conn.has("SET status = 'PAYMENT_FAILED'")

    def test_expiry_replay_is_a_noop(self):
        conn = FakeConn()   # batch no longer PAYMENT_PENDING
        assert run(GRS.expire_batch(conn, BATCH_ID, "abandoned_checkout")) is False
        assert not conn.has("UPDATE service_payments")

    def test_closed_batch_is_not_polled(self, provider):
        conn = FakeConn()
        assert run(GRS.refresh_batch(conn, BATCH_ID, registry=object())) == "closed"
        assert not provider["gw"].verified

    def test_sweep_polls_each_open_batch_once(self, monkeypatch):
        seen = []

        async def refresh(_cls, conn, batch_id, registry=None, *, sweep=False):
            seen.append((batch_id, sweep))
            return {0: "batch_completed", 1: "expired"}.get(len(seen) - 1, "unverified")
        monkeypatch.setattr(GRS, "refresh_batch", classmethod(refresh))
        b1, b2, b3 = uuid4(), uuid4(), uuid4()
        conn = FakeConn(fetches={"GROUP BY sp.batch_id": [{"batch_id": b} for b in (b1, b2, b3)]})
        stats = run(GRS.sweep(conn, registry=object()))
        assert seen == [(b1, True), (b2, True), (b3, True)]
        assert (stats["batches_checked"], stats["batches_completed"], stats["batches_failed"],
                stats["batches_unverified"]) == (3, 1, 1, 1)
        sel = next(s for _k, s, _a in conn.sql if "GROUP BY sp.batch_id" in s)
        assert "br.status = 'PAYMENT_PENDING'" in sel and "payment_method NOT IN ('cash', 'check')" in sel

    def test_citizen_refresh_is_throttled_per_batch(self, monkeypatch):
        reg = PaymentProcessorRegistry()
        calls = []

        async def refresh(_cls, conn, batch_id, registry=None, *, sweep=False):
            calls.append(batch_id)
            return "pending"
        monkeypatch.setattr(GRS, "refresh_batch", classmethod(refresh))
        lost = FakeConn(vals={"UPDATE service_payments SET gateway_checked_at": None})
        assert run(reg.refresh_open_batch(lost, BATCH_ID)) is None and not calls
        won = FakeConn(vals={"UPDATE service_payments SET gateway_checked_at": uuid4()})
        assert run(reg.refresh_open_batch(won, BATCH_ID)) == "pending" and calls == [BATCH_ID]
        claim = next(s for _k, s, _a in won.sql if "SET gateway_checked_at" in s)
        assert "ORDER BY id LIMIT 1" in claim and "INTERVAL '10 seconds'" in claim

    def test_refresh_error_does_not_break_the_screen(self, monkeypatch):
        reg = PaymentProcessorRegistry()

        async def boom(*a, **k):
            raise RuntimeError("x")
        monkeypatch.setattr(GRS, "refresh_batch", classmethod(lambda c, *a, **k: boom()))
        won = FakeConn(vals={"UPDATE service_payments SET gateway_checked_at": uuid4()})
        assert run(reg.refresh_open_batch(won, BATCH_ID)) == "unverified"


# ======================================================== 4. retry
def _items():
    return [
        {"service_request_id": uuid4(), "base_amount": Decimal("10000"), "total_amount": Decimal("10000"),
         "currency": "XAF", "calculation_details": '{"base_amount": 10000}', "item_order": 1},
        {"service_request_id": uuid4(), "base_amount": Decimal("20000"), "total_amount": Decimal("20000"),
         "currency": "XAF", "calculation_details": '{"base_amount": 20000}', "item_order": 0},
    ]


def _retry_conn(batch=None, open_count=0, items=None):
    return FakeConn(
        rows={"FROM batch_requests WHERE id = $1 FOR UPDATE": batch if batch is not None else _batch("PAYMENT_FAILED")},
        vals={"SELECT COUNT(*) FROM service_payments": open_count},
        fetches={"DISTINCT ON (sp.service_request_id)": items if items is not None else _items()},
    )


@pytest.fixture
def retry_env(monkeypatch):
    state = {"gateway": [], "status": [], "manual": [],
             "result": {"success": True, "payment_id": "prov-9", "external_reference": "prov-9",
                        "action_type": "wait_confirmation", "requires_action": True,
                        "instructions": {"flow": "push_request"}, "expires_at": None}}

    async def gateway(self, **kw):
        state["gateway"].append(kw)
        return state["result"]

    async def status(db, batch_id, status):
        state["status"].append(status)

    async def queue(db, batch_id, first):
        state["manual"].append(first)
    monkeypatch.setattr(BatchPersistService, "_initiate_gateway_batch", gateway)
    monkeypatch.setattr(bps_mod.batch_repository, "update_batch_status", status)
    monkeypatch.setattr(BatchPersistService, "_queue_manual_payments", staticmethod(queue))
    monkeypatch.setattr(BatchPersistService, "_publish_manual_event",
                        staticmethod(lambda *a, **k: state["manual"].append("event")))
    return state


class TestRetry:
    def _retry(self, conn, method="mobile_money", phone="+240222123456"):
        return run(BatchPersistService().retry_payment(
            conn, BATCH_ID, OWNER, method, phone_number=phone, provider_code="MUNI_DINERO"))

    def test_retry_creates_new_rows_and_reuses_the_gateway_code(self, retry_env):
        conn = _retry_conn()
        out = self._retry(conn)
        inserts = conn.args_of("INSERT INTO service_payments")
        assert len(inserts) == 2
        # item order kept (item 0 first), new SR- references, electronic open rows
        assert inserts[0][6] == Decimal("20000") and inserts[0][1].startswith("SR-LOT-2026-00042-000-")
        assert inserts[0][9:12] == ("processing", "submitted", False) and inserts[0][12] == BATCH_ID
        kw = retry_env["gateway"][0]
        assert kw["total_amount"] == Decimal("30000") and kw["provider_code"] == "MUNI_DINERO"
        assert kw["payment_method"] == "mobile_money" and kw["items_count"] == 2
        assert retry_env["status"] == ["PAYMENT_PENDING"]
        assert out["action_type"] == "wait_confirmation" and out["total_amount"] == 30000.0
        assert conn.has("SET LOCAL lock_timeout = '3s'") and conn.tx_log == ["begin", "commit"]

    def test_retry_with_cash_queues_the_counter_and_forgets_the_provider(self, retry_env):
        conn = _retry_conn()
        out = self._retry(conn, method="cash", phone=None)
        assert conn.has("SET gateway_transaction_id = NULL, gateway_reference = NULL")
        assert not retry_env["gateway"] and retry_env["manual"][-1] == "event"
        assert out["action_type"] == "agent_validation_cash"
        assert conn.args_of("INSERT INTO service_payments")[0][9:11] == ("pending", "pending_agent_review")

    @pytest.mark.parametrize("status", ["PAYMENT_PENDING", "PAID", "COMPLETED"])
    def test_wrong_status_is_409(self, retry_env, status):
        with pytest.raises(BatchPersistError) as e:
            self._retry(_retry_conn(batch=_batch(status)))
        assert e.value.code == "BATCH_NOT_RETRYABLE"
        assert br._persist_http_error(e.value).status_code == 409
        assert not retry_env["gateway"]

    def test_open_payment_left_is_409(self, retry_env):
        with pytest.raises(BatchPersistError) as e:
            self._retry(_retry_conn(open_count=1))
        assert e.value.code == "BATCH_NOT_RETRYABLE"

    def test_items_changed_is_409_never_a_wrong_total(self, retry_env):
        with pytest.raises(BatchPersistError) as e:
            self._retry(_retry_conn(items=_items()[:1]))
        assert e.value.code == "BATCH_ITEMS_CHANGED" and not retry_env["gateway"]
        assert br._persist_http_error(e.value).status_code == 409

    def test_foreign_batch_refused_inside_the_service_too(self, retry_env):
        with pytest.raises(BatchPersistError) as e:
            self._retry(_retry_conn(batch=_batch("PAYMENT_FAILED", submitted_by=uuid4())))
        assert e.value.code == "BATCH_NOT_FOUND"

    def test_provider_refusal_rolls_back(self, retry_env):
        retry_env["result"] = {"success": False, "error": "PROVIDER_NOT_AVAILABLE"}
        conn = _retry_conn()
        with pytest.raises(BatchPersistError) as e:
            self._retry(conn)
        assert e.value.code == "PROVIDER_NOT_AVAILABLE" and conn.tx_log[-1] == "rollback"
        assert not retry_env["status"]

    @pytest.mark.parametrize("method,phone,code", [
        (None, None, "PAYMENT_METHOD_REQUIRED"), ("bitcoin", None, "INVALID_PAYMENT_METHOD"),
        ("mobile_money", None, "PHONE_REQUIRED")])
    def test_method_contract_same_as_submit(self, retry_env, method, phone, code):
        with pytest.raises(BatchPersistError) as e:
            self._retry(_retry_conn(), method=method, phone=phone)
        assert e.value.code == code and br._persist_http_error(e.value).status_code == 422


def _user(uid=OWNER):
    return SimpleNamespace(id=uid, email="a@b.gq", phone_number="+240222123456")


class TestRetryRoute:
    @pytest.fixture
    def route_env(self, monkeypatch):
        state = {"batch": _batch("PAYMENT_FAILED"), "calls": []}

        async def find(db, batch_id):
            return state["batch"]

        async def retry(**kw):
            state["calls"].append(kw)
            return {"batch_reference": "LOT-2026-00042"}
        monkeypatch.setattr(br.batch_repository, "find_batch_by_id", find)
        monkeypatch.setattr(br.batch_persist_service, "retry_payment", retry)
        return state

    def _call(self, user):
        body = br.BatchRetryPaymentRequest(payment_method="mobile_money", phone_number="+240222123456",
                                           provider_code="MUNI_DINERO")
        return run(br.retry_batch_payment(body=body, batch_id=BATCH_ID, db=FakeConn(),
                                          current_user=user, _=None))

    def test_owner_retries_with_server_side_contact(self, route_env):
        self._call(_user())
        kw = route_env["calls"][0]
        assert kw["user_id"] == OWNER and kw["user_email"] == "a@b.gq"
        assert kw["provider_code"] == "MUNI_DINERO"

    def test_other_user_is_403_and_unknown_404(self, route_env):
        with pytest.raises(HTTPException) as e:
            self._call(_user(uuid4()))
        assert e.value.status_code == 403 and not route_env["calls"]
        route_env["batch"] = None
        with pytest.raises(HTTPException) as e:
            self._call(_user())
        assert e.value.status_code == 404

    def test_route_is_rate_limited_like_submit(self):
        src = (BACKEND / "app/modules/batch_requests/api/batch_routes.py").read_text(encoding="utf-8")
        for path in ('"/sessions/{session_id}/submit"', '"/{batch_id}/retry-payment"'):
            block = src[src.index(path):src.index(path) + 300]
            assert 'rate_limit_dep(endpoint="batch_payment_initiate"' in block

    def test_provider_code_is_validated(self):
        with pytest.raises(Exception):
            br.BatchRetryPaymentRequest(payment_method="mobile_money", provider_code="bad code")


# ======================================================== 5. cash batch drawer
class TestCashBatchDrawer:
    @pytest.fixture
    def cash_env(self, monkeypatch):
        rs_mod = importlib.import_module("app.modules.payments.services.receipt_service")
        state = {"attached": [], "receipts": []}
        session = {"id": uuid4(), "status": "open", "kind": "counter"}

        async def acquire(conn, agent_id, kind, **kw):
            conn.sql.append(("lock", "cash_sessions FOR UPDATE", ()))
            return session

        async def attach(conn, sess, payment_id, method, amount, created_by=None):
            state["attached"].append((payment_id, Decimal(str(amount))))

        async def receipt(db, payment_id, profile_id, paid_at=None):
            state["receipts"].append(str(payment_id))
            return {"receipt_number": "REC", "receipt_url": None, "pdf_bytes": None}

        async def after(self, db, payment_id, updated, *a, **k):
            return SimpleNamespace(error=None, payment_id=payment_id)
        monkeypatch.setattr(mp_mod.CashSessionService, "acquire_session", staticmethod(acquire))
        monkeypatch.setattr(mp_mod.CashSessionService, "attach_payment", staticmethod(attach))
        monkeypatch.setattr(rs_mod.receipt_service, "issue_receipt_for_validated_payment", receipt)
        monkeypatch.setattr(mp_mod.ManualValidationProcessor, "_after_validation", after)
        state["mp"] = mp_mod.manual_processor
        return state

    def _conn(self, siblings, fan_error=False):
        pid = uuid4()
        payment = {"id": pid, "batch_id": BATCH_ID, "workflow_status": "pending_agent_review",
                   "status": "pending", "payment_method": "cash", "entity_code": "TESORO",
                   "treasury_location_id": None, "service_request_id": uuid4(),
                   "total_amount": Decimal("10000")}

        def fan(sql, args):
            if fan_error:
                raise RuntimeError("fan-out failed")
            return siblings
        conn = FakeConn(
            vals={"FROM agent_profiles": uuid4(), "SELECT workflow_code FROM service_requests": "PASAPORTE"},
            rows={"SELECT * FROM service_payments WHERE id": payment,
                  "SET status = 'completed',\n                    workflow_status = 'completed',\n"
                  "                    paid_at = $2,\n                    validated_by_agent_id = $3::uuid":
                      {**payment, "status": "completed"}},
            fetches={"RETURNING id, total_amount": fan},
        )
        return conn, payment

    def test_every_sibling_lands_in_the_drawer_with_exact_total(self, cash_env):
        sibs = [{"id": uuid4(), "total_amount": Decimal("5000"), "payment_method": "cash"},
                {"id": uuid4(), "total_amount": Decimal("7000"), "payment_method": "cash"}]
        conn, payment = self._conn(sibs)
        profile = str(uuid4())
        res = run(cash_env["mp"].validate_payment(conn, str(payment["id"]), profile))
        assert res.error is None
        assert [a[0] for a in cash_env["attached"]] == [payment["id"], sibs[0]["id"], sibs[1]["id"]]
        assert sum(a[1] for a in cash_env["attached"]) == Decimal("22000")
        # lock order: drawer → batch → batch payments (id order) → payment update
        order = [conn.index_of("cash_sessions FOR UPDATE"),
                 conn.index_of("FROM batch_requests WHERE id = $1 FOR UPDATE"),
                 conn.index_of("ORDER BY id FOR UPDATE"),
                 conn.index_of("validation_comment = $4")]
        assert order == sorted(order)
        # the fan-out stores the agent PROFILE id
        assert conn.args_of("RETURNING id, total_amount")[0][2] == profile
        # receipts: the validated payment + each sibling, after commit
        assert cash_env["receipts"] == [str(payment["id"]), str(sibs[0]["id"]), str(sibs[1]["id"])]
        assert conn.tx_log == ["begin", "commit"]

    def test_fan_out_failure_rolls_the_validation_back(self, cash_env):
        conn, payment = self._conn([], fan_error=True)
        res = run(cash_env["mp"].validate_payment(conn, str(payment["id"]), str(uuid4())))
        assert res.error and conn.tx_log[-1] == "rollback"
        assert not cash_env["attached"] and not cash_env["receipts"]

    def test_counter_payments_join_the_collecting_entity_queue(self, monkeypatch):
        from app.modules.payments.handlers import payment_assignment_handler as pah

        async def loc(conn, sr, entity):
            return "loc-1"
        monkeypatch.setattr(pah, "resolve_treasury_location", loc)
        conn = FakeConn()
        run(BatchPersistService._queue_manual_payments(conn, BATCH_ID, uuid4()))
        sql, args = next((s, a) for _k, s, a in conn.sql if "UPDATE service_payments" in s)
        # overwritten like the single cash handler (the insert trigger filled
        # the request's entity, which hid the batch from the counter)
        assert "SET entity_code = $2," in sql and "COALESCE(entity_code" not in sql
        assert args == (BATCH_ID, "TESORO", "loc-1")


# ======================================================== 6. free batch
@pytest.fixture
def submit_env(monkeypatch):
    we_mod = importlib.import_module("app.modules.service_requests.services.workflow_engine")
    state = {"total": 0, "free": True, "status": [], "enqueued": [], "events": [], "free_checks": []}
    ben = {"id": "b1", "name": "Ana", "status": "READY"}

    async def get_session(sid, uid):
        return {"status": "PAYMENT_PENDING", "per_item_tariffs": {"b1": {"total_amount": state["total"]}},
                "ready_beneficiaries": ["b1"], "total_amount": state["total"], "currency": "XAF",
                "beneficiaries": [ben], "workflow_code": "PASAPORTE", "item_documents": {},
                "form_data_grid": {}, "shared_documents": []}

    async def noop(*a, **k):
        return None

    async def sites(db, wf):
        return [{"entity_code": "DGPOLICIA", "id": uuid4(), "is_main_office": True}]

    async def create_batch(**kw):
        return {"id": BATCH_ID, "reference": "LOT-2026-00042"}

    async def sr_create(**kw):
        return {"id": uuid4(), "reference": "SRV-1"}

    async def status(db, batch_id, status):
        state["status"].append(status)

    async def enqueue(db, batch_id):
        state["enqueued"].append(batch_id)
        return 1

    class _Cache:
        class _backend:
            @staticmethod
            async def _get_client():
                raise RuntimeError("no redis in tests")
    async def is_free(db, workflow_code, solicitud_type):
        state["free_checks"].append((workflow_code, solicitud_type))
        return state["free"]

    foc_mod = importlib.import_module("app.modules.service_requests.services.free_of_charge")
    monkeypatch.setattr(foc_mod, "is_free_of_charge", is_free)
    monkeypatch.setattr(bss_mod.batch_session_service, "get_session", get_session)
    monkeypatch.setattr(bss_mod.batch_session_service, "update_session_fields", noop)
    monkeypatch.setattr(bss_mod.batch_session_service, "delete_session", noop)
    monkeypatch.setattr(bss_mod.batch_session_service, "cache", _Cache, raising=False)
    monkeypatch.setattr(we_mod, "resolve_workflow_sites", sites)
    monkeypatch.setattr(bps_mod.batch_repository, "create_batch", create_batch)
    monkeypatch.setattr(bps_mod.batch_repository, "update_batch", noop)
    monkeypatch.setattr(bps_mod.batch_repository, "update_batch_status", status)
    monkeypatch.setattr(bps_mod.service_request_repository, "create", sr_create)
    monkeypatch.setattr(bps_mod.service_request_repository, "update_status", noop)
    monkeypatch.setattr(bps_mod.service_request_repository, "update_amounts", noop)
    monkeypatch.setattr(BatchPersistService, "_enqueue_submitted_requests", staticmethod(enqueue))
    monkeypatch.setattr(BatchPersistService, "_publish_batch_submitted_event",
                        staticmethod(lambda **kw: state["events"].append(kw)))
    return state


class TestFreeBatch:
    def _submit(self, method=None, phone=None):
        conn = FakeConn(rows={"INSERT INTO batch_request_items": {"id": uuid4()}})
        out = run(BatchPersistService().submit_batch("s1", OWNER, conn, method, phone_number=phone))
        return out, conn

    def test_free_batch_without_method_creates_no_payment(self, submit_env):
        out, conn = self._submit()
        assert not conn.has("INSERT INTO service_payments")
        upd = next(s for _k, s, _a in conn.sql if "UPDATE service_requests" in s)
        assert "status = 'SUBMITTED'" in upd and "payment_status = 'not_required'" in upd
        assert submit_env["enqueued"] == [BATCH_ID] and submit_env["status"] == ["PAID"]
        assert out["action_type"] == "none" and out["requires_action"] is False
        assert submit_env["events"][0]["payment_method"] == "not_required"
        assert submit_env["free_checks"] == [("PASAPORTE", "expedicion")]

    def test_a_zero_total_without_an_explicit_zero_tariff_is_refused(self, submit_env):
        # A missing tariff or a calculation error also prices at 0: it must
        # not let the batch skip the payment.
        submit_env["free"] = False
        with pytest.raises(BatchPersistError) as e:
            self._submit()
        assert e.value.code == "TARIFF_NOT_CONFIGURED"
        assert br._persist_http_error(e.value).status_code == 422
        assert submit_env["status"] == [] and submit_env["enqueued"] == []

    def test_free_batch_with_a_method_is_409(self, submit_env):
        with pytest.raises(BatchPersistError) as e:
            self._submit(method="cash")
        assert e.value.code == "NO_PAYMENT_REQUIRED"
        assert br._persist_http_error(e.value).status_code == 409

    def test_paid_batch_without_method_is_422(self, submit_env):
        submit_env["total"] = 5000
        with pytest.raises(BatchPersistError) as e:
            self._submit()
        assert e.value.code == "PAYMENT_METHOD_REQUIRED"
        assert br._persist_http_error(e.value).status_code == 422

    def test_paid_cash_batch_still_creates_counter_payments(self, submit_env, monkeypatch):
        submit_env["total"] = 5000
        queued = []

        async def queue(db, batch_id, first):
            queued.append(batch_id)
        monkeypatch.setattr(BatchPersistService, "_queue_manual_payments", staticmethod(queue))
        monkeypatch.setattr(BatchPersistService, "_publish_manual_event", staticmethod(lambda *a, **k: None))
        out, conn = self._submit(method="cash")
        assert len(conn.args_of("INSERT INTO service_payments")) == 1
        assert queued == [BATCH_ID] and submit_env["status"] == ["PAYMENT_PENDING"]
        assert out["action_type"] == "agent_validation_cash"

    def test_route_accepts_a_missing_method(self):
        src = (BACKEND / "app/modules/batch_requests/api/batch_routes.py").read_text(encoding="utf-8")
        assert "payment_method: Optional[str] = Body(None, embed=True)" in src


# ======================================================== 7. payment-status endpoint
class TestPaymentStatusEndpoint:
    @pytest.fixture
    def status_env(self, monkeypatch):
        from app.modules.payments.services.connectors import provider_service as ps
        from app.modules.payments.services.processors import registry as reg_mod
        state = {"batch": _batch(), "refreshed": [], "latest": {
            "status": "processing", "payment_method": "mobile_money", "gateway_flow": "payer_initiated",
            "gateway_provider": "GETESA_MONEY", "expires_at": datetime(2026, 12, 21, 12, tzinfo=timezone.utc)}}

        async def find(db, batch_id):
            return state["batch"]

        async def refresh(db, batch_id):
            state["refreshed"].append(batch_id)
            return "pending"

        async def instr(conn, payment):
            if payment["gateway_flow"] not in ("push_request", "payer_initiated"):
                return None
            return {"flow": payment["gateway_flow"], "payment_reference": payment["payment_reference"],
                    "merchant_code": "TESORO01"}

        async def methods(conn, reg):
            return [{"code": "cash"}]
        monkeypatch.setattr(br.batch_repository, "find_batch_by_id", find)
        monkeypatch.setattr(reg_mod.payment_processor_registry, "refresh_open_batch", refresh)
        monkeypatch.setattr(routing, "payment_instructions", instr)
        monkeypatch.setattr(ps, "citizen_methods_info", methods)
        return state

    def _get(self, state, user=None):
        conn = FakeConn(rows={"FROM service_payments": state["latest"]})
        out = run(br.get_batch_payment_status(batch_id=BATCH_ID, db=conn, current_user=user or _user(), _=None))
        return br.BatchPaymentStatusResponse.model_validate(out)

    def test_open_wallet_batch_refreshes_and_serves_server_instructions(self, status_env):
        out = self._get(status_env)
        assert status_env["refreshed"] == [BATCH_ID]
        assert out.status == "processing" and out.paid is False and out.can_retry is False
        assert out.instructions == {"flow": "payer_initiated", "merchant_code": "TESORO01",
                                    "payment_reference": "BATCH-20261221-ABCD1234"}
        assert out.expires_at is not None and out.payment_methods == []

    def test_failed_batch_offers_retry_and_methods(self, status_env):
        status_env["batch"] = _batch("PAYMENT_FAILED")
        status_env["latest"] = {**status_env["latest"], "status": "cancelled"}
        out = self._get(status_env)
        assert not status_env["refreshed"]
        assert out.batch_status == BatchStatus.PAYMENT_FAILED and out.can_retry
        assert out.last_payment_status == "cancelled" and out.instructions is None
        assert out.expires_at is None and out.payment_methods == [{"code": "cash"}]

    def test_free_batch_is_not_required_and_paid(self, status_env):
        status_env["batch"] = _batch("PAID")
        status_env["latest"] = None
        out = self._get(status_env)
        assert (out.status, out.paid, out.last_payment_status) == ("not_required", True, None)

    def test_cash_batch_is_never_sent_to_a_provider(self, status_env):
        status_env["latest"] = {**status_env["latest"], "payment_method": "cash", "status": "pending",
                                "gateway_flow": None}
        out = self._get(status_env)
        assert not status_env["refreshed"] and out.instructions is None

    def test_other_user_is_refused(self, status_env):
        with pytest.raises(HTTPException) as e:
            self._get(status_env, user=_user(uuid4()))
        assert e.value.status_code == 403


# ======================================================== wiring
class TestWiring:
    def test_gateway_initiation_stores_the_merchant_reference(self):
        src = (BACKEND / "app/modules/batch_requests/services/batch_persist_service.py").read_text(encoding="utf-8")
        assert "SET gateway_transaction_id = $2, gateway_reference = $3" in src
        assert "WHERE batch_id = $1 AND status IN ('pending', 'processing')\n        \"\"\", batch_id, code" in src

    def test_batch_status_enum_has_payment_failed(self):
        assert BatchStatus("PAYMENT_FAILED") is BatchStatus.PAYMENT_FAILED

    def test_outcomes_stay_inside_the_355_check(self):
        src = (BACKEND / "app/modules/payments/services/gateway_reconciliation_service.py").read_text(encoding="utf-8")
        body = src[src.index("async def _unmatched"):src.index("# ============================================================ helpers")]
        for outcome in ("released", "ignored", "batch_completed"):
            assert f'"{outcome}"' in body
        assert grs.REVIEW_REASONS.count("late_payment") == 1
