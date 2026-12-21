"""
Phase F1 — electronic payment hardening (2026-12-19, migration 355).

Bugs closed:
  1. any webhook with a merchant reference completed the payment, even a
     "failed" one; unknown statuses were mapped to "failed" (obligations
     released while the bank may have taken the money);
  2. no amount / currency check;
  3. completion not transactional, no lock order, errors swallowed with 200;
  4. dedup on (bank, reference) only — pending then success lost the success;
  5. a payment paid after its cancellation was lost;
  6. abandoned checkouts only expired for licence payments, once a day, and an
     unreachable gateway was read as "still processing" (cancel on doubt);
  7. webhook secret read from a plaintext table column, 401 instead of
     fail-closed when missing;
  8. BANGE amount sent as float, unknown bank re-labelled ECOBANK;
  9. bank configuration endpoint accepted internal URLs (SSRF).
"""

import asyncio
import contextlib
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.modules.payments.services import gateway_reconciliation_service as grs
from app.modules.payments.services.gateway_reconciliation_service import (
    GatewayEvent,
    GatewayReconciliationService as GRS,
    ReviewError,
    normalize_gateway_status,
    xaf_units,
)

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"
MIGRATION = BACKEND / "database" / "migrations" / "355_gateway_payment_hardening.sql"


def _src(rel):
    return (APP / rel).read_text(encoding="utf-8")


def run(coro):
    return asyncio.run(coro)


class FakeConn:
    """asyncpg stand-in routing by SQL substring; records SQL + tx log."""

    def __init__(self, rows=None, vals=None, fetches=None):
        self.rows = rows or {}
        self.vals = vals or {}
        self.fetches = fetches or {}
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
        self.tx_log.append(("execute", sql.strip().split("\n")[0][:60]))
        return "UPDATE 1"

    def index_of(self, needle):
        return next(i for i, (_k, s, _a) in enumerate(self.sql) if needle in s)


def _payment(status="processing", amount="50000.00", currency="XAF", **kw):
    p = {"id": uuid4(), "status": status, "total_amount": Decimal(amount),
         "currency": currency, "payment_reference": "SR-20261219-ABCD",
         "user_id": uuid4(), "service_request_id": uuid4(),
         "payment_method": "mobile_money", "bank_transaction_id": None,
         "gateway_transaction_id": "chk-1", "fee_type": None}
    p.update(kw)
    return p


@pytest.fixture
def spy(monkeypatch):
    """Record completion / release / side effects instead of running them."""
    state = {"completed": [], "released": [], "effects": [], "alerts": [], "tx_at_effects": None}

    async def complete(_cls, conn, p, ref, bt_id, user_id=None):
        state["completed"].append((p["id"], ref, bt_id))
        return {"payment": {**p, "status": "completed"}, "paid_at": datetime.now(timezone.utc)}

    async def fail_locked(conn, pid, status, reason):
        state["released"].append((pid, status, reason))
        return 1

    async def effects(_cls, conn, payment, paid_at):
        state["effects"].append(payment["id"])
        state["tx_at_effects"] = list(conn.tx_log)

    async def alert(conn, data):
        state["alerts"].append(data)
        return 1

    monkeypatch.setattr(GRS, "complete_payment", classmethod(complete))
    monkeypatch.setattr(GRS, "_fail_locked", staticmethod(fail_locked))
    monkeypatch.setattr(GRS, "completion_side_effects", classmethod(effects))
    monkeypatch.setattr(GRS, "alert_review", staticmethod(alert))
    return state


def _conn_for(payment, *, duplicate=False, licences=()):
    event_id = None if duplicate else uuid4()
    return FakeConn(
        vals={
            "INSERT INTO payment_gateway_events": event_id,
            "SELECT id FROM service_payments WHERE payment_reference": payment["id"] if payment else None,
            "INSERT INTO bank_transactions": uuid4(),
        },
        rows={
            "FROM service_payments WHERE id = $1 FOR UPDATE": payment,
            "FROM payment_gateway_events\n                    WHERE provider": {
                "id": uuid4(), "service_payment_id": None, "bank_transaction_id": None},
        },
        fetches={"SELECT DISTINCT license_id": [{"license_id": lic} for lic in licences]},
    )


def _event(status="succeeded", amount="50000", currency="XAF", source="webhook", **kw):
    ev = GatewayEvent(provider="ECOBANK", provider_reference="TX-1", status=status,
                      source=source, merchant_reference="SR-20261219-ABCD",
                      amount=Decimal(amount) if amount is not None else None,
                      currency=currency, raw={"k": "v"})
    for k, v in kw.items():
        setattr(ev, k, v)
    return ev


# ============================================================ normalisation

@pytest.mark.parametrize("raw,expected", [
    ("success", "succeeded"), ("SUCCESSFUL", "succeeded"), ("completed", "succeeded"),
    ("paid", "succeeded"), ("CAPTURED", "succeeded"),
    ("failed", "failed"), ("DECLINED", "failed"), ("expired", "failed"),
    ("cancelled", "cancelled"), ("VOIDED", "cancelled"),
    ("pending", "pending"), ("processing", "pending"), ("AUTHORIZED", "pending"),
    ("refunded", "unknown"), ("weird", "unknown"), ("", "unknown"), (None, "unknown"),
])
def test_status_normalisation(raw, expected):
    assert normalize_gateway_status(raw) == expected


@pytest.mark.parametrize("value,expected", [
    (Decimal("50000"), 50000), (Decimal("50000.00"), 50000), ("12", 12), (7, 7),
    (Decimal("50000.5"), None), ("abc", None), (None, None), (True, None),
    (Decimal("NaN"), None),
])
def test_xaf_units(value, expected):
    assert xaf_units(value) == expected


def test_gateway_mappers_never_turn_unknown_into_failure():
    from app.modules.payments.services.gateways.bange_gateway import BANGEGateway
    from app.modules.payments.services.gateways.ecobank_gateway import EcobankGateway
    from app.modules.payments.services.gateways.mastercard_gateway import MastercardGateway

    assert BANGEGateway._map_webhook_status("weird") == "unknown"
    assert BANGEGateway._map_webhook_status("cancelled") == "cancelled"
    assert EcobankGateway._map_webhook_status("weird") == "unknown"
    assert EcobankGateway._map_webhook_status("cancelled") == "cancelled"
    gw = object.__new__(BANGEGateway)
    assert gw.map_status_to_internal("weird") == "unknown"
    assert object.__new__(EcobankGateway).map_status_to_internal("??") == "unknown"
    assert object.__new__(MastercardGateway).map_status_to_internal("??") == "unknown"


def test_mpgs_authorization_is_not_money_received():
    from app.modules.payments.services.gateways.mastercard_gateway import MastercardGateway

    m = MastercardGateway._map_webhook_status
    assert m("SUCCESS", "AUTHORIZED") == "pending"
    assert m("SUCCESS", "CAPTURED") == "success"
    assert m("FAILURE", "VOIDED") == "cancelled"
    assert m("FAILURE", "DECLINED") == "failed"
    assert m("X", "Y") == "unknown"


def test_webhook_amount_is_none_when_missing_never_zero():
    from app.modules.payments.services.gateways.bange_gateway import BANGEGateway
    from app.modules.payments.services.gateways.ecobank_gateway import EcobankGateway

    gw = object.__new__(BANGEGateway)
    assert gw.parse_webhook_data({"payment_id": "p", "reference": "r", "status": "paid"}).amount is None
    eco = object.__new__(EcobankGateway)
    eco.bank_code = "ECOBANK"
    assert eco.parse_webhook_data({"transactionId": "t", "status": "SUCCESS"}).amount is None


def test_bange_parser_accepts_legacy_payload_fields():
    from app.modules.payments.services.gateways.bange_gateway import BANGEGateway

    data = object.__new__(BANGEGateway).parse_webhook_data({
        "event_type": "payment.success", "bank_reference": "B-1",
        "merchant_reference": "SR-1", "transaction_date": "2026-12-19T08:00:00Z",
        "amount": "50000", "currency": "XAF", "status": "success",
        "account_holder": "ACME",
    })
    assert (data.bank_reference, data.merchant_reference, data.status) == ("B-1", "SR-1", "success")
    assert data.amount == Decimal("50000") and data.transaction_date.tzinfo is not None
    assert data.account_holder_name == "ACME"


# ============================================================ process_event

def test_duplicate_event_is_a_no_op(spy):
    p = _payment()
    conn = _conn_for(p, duplicate=True)
    out = run(GRS.process_event(conn, _event()))
    assert out.duplicate
    assert not spy["completed"] and not spy["released"]
    assert not any("FOR UPDATE" in s and "service_payments" in s for _k, s, _a in conn.sql)


def test_event_idempotency_key_includes_status():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "UNIQUE (provider, provider_reference, event_status)" in sql
    src = _src("modules/payments/services/gateway_reconciliation_service.py")
    assert "ON CONFLICT (provider, provider_reference, event_status) DO NOTHING" in src


def test_success_completes_with_lock_order_and_effects_after_commit(spy):
    p = _payment()
    conn = _conn_for(p, licences=[uuid4()])
    out = run(GRS.process_event(conn, _event()))
    assert out.outcome == "completed"
    assert spy["completed"] and spy["completed"][0][0] == p["id"]
    assert conn.index_of("FROM commercial_licenses") < conn.index_of(
        "FROM service_payments WHERE id = $1 FOR UPDATE")
    assert conn.index_of("INSERT INTO payment_gateway_events") < conn.index_of("FROM commercial_licenses")
    # receipt / e-mails only once the transaction is committed
    assert spy["effects"] == [p["id"]] and spy["tx_at_effects"][-1] == "commit"
    assert ("execute", "SET LOCAL lock_timeout = '3s'") in conn.tx_log


@pytest.mark.parametrize("amount,currency,reason", [
    ("49999", "XAF", "amount_mismatch"),
    ("50001", "XAF", "amount_mismatch"),
    ("50000.50", "XAF", "non_integer_amount"),
    ("50000", "EUR", "currency_mismatch"),
    (None, "XAF", "amount_missing"),
])
def test_integrity_problems_go_to_review_never_applied(spy, amount, currency, reason):
    p = _payment()
    conn = _conn_for(p)
    out = run(GRS.process_event(conn, _event(amount=amount, currency=currency)))
    assert (out.outcome, out.review_reason) == ("review", reason)
    assert not spy["completed"] and not spy["released"]
    assert spy["alerts"] and spy["alerts"][0]["review_reason"] == reason
    upd = next(a for k, s, a in conn.sql if "UPDATE payment_gateway_events" in s)
    assert upd[1] == "review" and upd[4] == reason


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_failure_releases_open_payment_only(spy, status):
    p = _payment()
    out = run(GRS.process_event(_conn_for(p), _event(status=status)))
    assert out.outcome == "released"
    assert spy["released"] == [(p["id"], status, f"gateway_{status}")]
    assert not spy["completed"]


def test_failure_on_completed_payment_changes_nothing(spy):
    p = _payment(status="completed")
    out = run(GRS.process_event(_conn_for(p), _event(status="failed")))
    assert out.outcome == "ignored" and not spy["released"]


@pytest.mark.parametrize("status", ["pending", "unknown", "bogus"])
def test_pending_or_unknown_changes_nothing(spy, status):
    p = _payment()
    out = run(GRS.process_event(_conn_for(p), _event(status=status)))
    assert out.outcome == "ignored"
    assert not spy["completed"] and not spy["released"]


def test_money_after_cancellation_is_a_late_payment_review(spy):
    p = _payment(status="cancelled")
    conn = _conn_for(p)
    out = run(GRS.process_event(conn, _event()))
    assert (out.outcome, out.review_reason) == ("review", "late_payment")
    assert out.bank_transaction_id is not None  # the money is kept in the ledger
    bt = next(a for k, s, a in conn.sql if "INSERT INTO bank_transactions" in s)
    assert bt[8] == "unreconciled" and bt[7] is None
    assert not spy["completed"]


def test_webhook_after_poll_links_the_bank_credit_once(spy):
    p = _payment(status="completed")
    conn = _conn_for(p)
    out = run(GRS.process_event(conn, _event()))
    assert out.outcome == "linked"
    assert any("SET bank_transaction_id" in s for _k, s, _a in conn.sql)
    p2 = _payment(status="completed", bank_transaction_id=uuid4())
    out2 = run(GRS.process_event(_conn_for(p2), _event()))
    assert out2.outcome == "ignored"


def test_poll_success_does_not_write_bank_ledger(spy):
    p = _payment()
    conn = _conn_for(p)
    out = run(GRS.process_event(conn, _event(source="poll", payment_id=p["id"])))
    assert out.outcome == "completed"
    assert not any("INSERT INTO bank_transactions" in s for _k, s, _a in conn.sql)


def test_unmatched_money_is_reviewed(spy):
    conn = _conn_for(None)
    out = run(GRS.process_event(conn, _event()))
    assert (out.outcome, out.review_reason) == ("review", "unmatched")
    assert spy["alerts"]


def test_unmatched_batch_payment_checks_amount(spy, monkeypatch):
    import importlib
    bps = importlib.import_module("app.modules.batch_requests.services.batch_persist_service")
    fan = []

    async def fan_out(db, batch_id, paid_at, agent_profile_id=None):
        fan.append(batch_id)
        return {}

    monkeypatch.setattr(bps.BatchPersistService, "fan_out_batch_completion", staticmethod(fan_out))
    bid = uuid4()
    conn = _conn_for(None)
    conn.rows["FROM batch_requests"] = {"id": bid, "status": "PAYMENT_PENDING", "total_amount": Decimal("90000"), "currency": "XAF"}
    out = run(GRS.process_event(conn, _event(amount="90000")))
    assert out.outcome == "batch_completed" and fan == [bid]

    conn2 = _conn_for(None)
    conn2.rows["FROM batch_requests"] = {"id": bid, "status": "PAYMENT_PENDING", "total_amount": Decimal("90000"), "currency": "XAF"}
    out2 = run(GRS.process_event(conn2, _event(amount="10")))
    assert out2.review_reason == "amount_mismatch" and fan == [bid]


def test_poll_adapter_skips_unverifiable_answers(spy):
    p = _payment()
    conn = _conn_for(p)
    assert run(GRS.apply_status_check(conn, p, "ECOBANK",
                                      SimpleNamespace(error="timeout", status="failed"))) is None
    out = run(GRS.apply_status_check(conn, p, "ECOBANK", SimpleNamespace(
        error=None, status="processing", external_id="chk-1")))
    assert out.outcome == "ignored" and not spy["released"]
    out = run(GRS.apply_status_check(conn, p, "ECOBANK", SimpleNamespace(
        error=None, status="completed", external_id="chk-1", amount=Decimal("50000"),
        currency="XAF", paid_at=None, raw_data={})))
    assert out.outcome == "completed"


# ============================================================ processors

@pytest.mark.parametrize("module", [
    "app.modules.payments.services.processors.gateway_processor",
    "app.modules.payments.services.processors.bange_processor",
])
def test_processor_poll_never_reports_unverified_as_processing(monkeypatch, module):
    import importlib
    from app.modules.payments.models.payment import PaymentStatus
    mod = importlib.import_module(module)
    cls = next(v for k, v in vars(mod).items()
               if isinstance(v, type) and k.endswith("Processor") and v.__module__ == mod.__name__)
    proc = object.__new__(cls)

    async def verify(_ref):
        return SimpleNamespace(error="HTTP 502", status="failed", paid=False)

    proc.gateway = SimpleNamespace(verify_payment=verify, bank_code="BANGE")
    conn = FakeConn(rows={"FROM service_payments WHERE id": _payment()})
    res = run(proc.check_status(conn, "pid"))
    assert res.error == "HTTP 502" and res.status == PaymentStatus.PROCESSING


def test_processors_have_no_private_completion_left():
    for rel in ("modules/payments/services/processors/gateway_processor.py",
                "modules/payments/services/processors/bange_processor.py"):
        src = _src(rel)
        assert "_mark_payment_completed" not in src
        assert "GatewayReconciliationService.apply_status_check" in src


# ============================================================ webhook route

class _FakeGateway:
    bank_code = "ECOBANK"
    bank_name = "Eco"

    def __init__(self, secret="s3cret", parsed_bank="ECOBANK", when=None):
        self.webhook_secret = secret
        self._bank = parsed_bank
        self._when = when

    def is_webhook_configured(self):
        return bool(self.webhook_secret)

    def get_webhook_signature_header(self):
        return "X-Sig"

    def get_webhook_routing_code(self):
        return "ECOBANK"

    def verify_webhook_signature(self, body, sig):
        exp = hmac.new(self.webhook_secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(exp, sig)

    def parse_webhook_data(self, payload):
        from app.modules.payments.services.gateways.base import GatewayWebhookData
        return GatewayWebhookData(
            bank_code=self._bank, bank_reference=payload["id"],
            merchant_reference=payload["ref"], status=payload["status"],
            amount=Decimal(str(payload["amount"])), currency="XAF",
            transaction_date=self._when)


@pytest.fixture
def webhook_client(monkeypatch):
    from app.database.connection import get_database
    from app.modules.webhooks.api import webhook_routes as wr

    state = {"events": [], "raise": None, "gateway": _FakeGateway()}

    async def process(_cls, conn, ev):
        if state["raise"]:
            raise state["raise"]
        state["events"].append(ev)
        return grs.ReconcileOutcome("completed", event_id=uuid4())

    monkeypatch.setattr(GRS, "process_event", classmethod(process))
    monkeypatch.setattr(wr.payment_processor_registry, "get_gateway_by_bank_code",
                        lambda code: SimpleNamespace(gateway=state["gateway"])
                        if code in ("ECOBANK", "BANGE") else None)
    app = FastAPI()
    app.include_router(wr.router, prefix="/api/v1/webhooks")
    app.dependency_overrides[get_database] = lambda: FakeConn()
    return TestClient(app), state


def _signed(body, secret="s3cret"):
    raw = json.dumps(body).encode()
    return raw, {"X-Sig": hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest(),
                 "Content-Type": "application/json"}


BODY = {"id": "TX-9", "ref": "SR-1", "status": "SUCCESS", "amount": 50000}


def test_webhook_signed_event_goes_to_reconciliation(webhook_client):
    client, state = webhook_client
    raw, headers = _signed(BODY)
    r = client.post("/api/v1/webhooks/ecobank", content=raw, headers=headers)
    assert r.status_code == 200 and r.json()["outcome"] == "completed"
    ev = state["events"][0]
    assert (ev.provider, ev.provider_reference, ev.status, ev.source) == ("ECOBANK", "TX-9", "succeeded", "webhook")


def test_webhook_fails_closed_without_secret(webhook_client):
    client, state = webhook_client
    state["gateway"] = _FakeGateway(secret="")
    raw, headers = _signed(BODY, secret="x")
    assert client.post("/api/v1/webhooks/ecobank", content=raw, headers=headers).status_code == 503
    assert not state["events"]


def test_webhook_rejects_bad_or_missing_signature(webhook_client):
    client, state = webhook_client
    raw, headers = _signed(BODY, secret="wrong")
    assert client.post("/api/v1/webhooks/ecobank", content=raw, headers=headers).status_code == 401
    assert client.post("/api/v1/webhooks/ecobank", content=raw,
                       headers={"Content-Type": "application/json"}).status_code == 401
    assert not state["events"]


def test_webhook_unknown_bank_code_is_400_not_relabelled(webhook_client):
    client, state = webhook_client
    state["gateway"] = _FakeGateway(parsed_bank="PAYPAL")
    raw, headers = _signed(BODY)
    assert client.post("/api/v1/webhooks/ecobank", content=raw, headers=headers).status_code == 400
    assert "else BankCode.ECOBANK" not in _src("modules/webhooks/api/webhook_routes.py")


def test_webhook_unconfigured_route_is_404(webhook_client):
    client, _ = webhook_client
    raw, headers = _signed(BODY)
    assert client.post("/api/v1/webhooks/bgfi", content=raw, headers=headers).status_code == 404


def test_webhook_future_dated_event_rejected(webhook_client):
    client, state = webhook_client
    state["gateway"] = _FakeGateway(when=datetime.now(timezone.utc) + timedelta(hours=2))
    raw, headers = _signed(BODY)
    assert client.post("/api/v1/webhooks/ecobank", content=raw, headers=headers).status_code == 400


def test_webhook_processing_error_makes_the_bank_retry(webhook_client):
    client, state = webhook_client
    state["raise"] = RuntimeError("db down")
    raw, headers = _signed(BODY)
    assert client.post("/api/v1/webhooks/ecobank", content=raw, headers=headers).status_code == 500


def test_webhook_oversized_body_rejected(webhook_client):
    client, _ = webhook_client
    raw, headers = _signed({**BODY, "pad": "x" * 70_000})
    assert client.post("/api/v1/webhooks/ecobank", content=raw, headers=headers).status_code == 413


def test_bange_legacy_and_generic_paths_share_the_pipeline(webhook_client):
    client, state = webhook_client
    raw, headers = _signed(BODY)
    assert client.post("/api/v1/webhooks/bange", content=raw, headers=headers).status_code == 200
    assert client.post("/api/v1/webhooks/BANGE", content=raw, headers=headers).status_code == 200
    assert len(state["events"]) == 2


# ============================================================ secrets / amounts

def test_webhook_secret_single_source():
    routes = _src("modules/webhooks/api/webhook_routes.py")
    repo = _src("modules/webhooks/repositories/webhook_repository.py")
    models = _src("modules/webhooks/models/webhook.py")
    assert "webhook_secret" not in routes
    assert "webhook_secret" not in repo
    assert "webhook_secret: Optional[str]" not in models
    from app.modules.webhooks.models import BankConfigurationCreate, BankConfigurationUpdate
    assert "webhook_secret" not in BankConfigurationCreate.model_fields
    assert "webhook_secret" not in BankConfigurationUpdate.model_fields
    assert "UPDATE bank_configurations SET webhook_secret = NULL" in MIGRATION.read_text(encoding="utf-8")


def test_bange_signature_constant_time_and_both_formats():
    from app.modules.payments.services.gateways.bange_gateway import BANGEGateway

    gw = object.__new__(BANGEGateway)
    gw.webhook_secret = "k"
    body = b'{"a":1}'
    digest = hmac.new(b"k", body, hashlib.sha256).hexdigest()
    assert gw.verify_webhook_signature(body, f"sha256={digest}")
    assert gw.verify_webhook_signature(body, digest)
    assert not gw.verify_webhook_signature(body, "sha256=" + "0" * 64)
    assert not gw.verify_webhook_signature(body, "")
    assert "hmac.compare_digest" in _src("modules/payments/services/gateways/bange_gateway.py")
    gw.webhook_secret = None
    assert not gw.is_webhook_configured()


def test_xaf_amount_sent_as_integer():
    from app.modules.payments.services.gateways.base import xaf_integer_amount

    assert xaf_integer_amount(Decimal("50000.00")) == 50000
    for bad in (Decimal("50000.5"), Decimal("0"), Decimal("-5")):
        with pytest.raises(ValueError):
            xaf_integer_amount(bad)
    bange = _src("modules/payments/services/gateways/bange_gateway.py")
    assert '"amount": _xaf_integer(request.amount)' in bange and "float(request.amount)" not in bange
    for rel in ("ecobank_gateway.py", "mastercard_gateway.py"):
        assert "str(xaf_integer_amount(request.amount))" in _src(f"modules/payments/services/gateways/{rel}")


# ============================================================ SSRF

@pytest.mark.parametrize("url", [
    "http://169.254.169.254/computeMetadata/v1/",
    "https://metadata.google.internal/x",
    "https://10.0.0.5/api",
    "http://api.bange.gq",
    "https://localhost/x",
])
def test_bank_endpoint_rejects_internal_urls(url):
    from app.modules.webhooks.models import (
        BankCode,
        BankConfigurationCreate,
        BankConfigurationUpdate,
    )

    with pytest.raises(ValidationError):
        BankConfigurationCreate(bank_code=BankCode.BANGE, bank_name="B",
                                treasury_account_number="1", api_endpoint=url)
    with pytest.raises(ValidationError):
        BankConfigurationUpdate(api_endpoint=url)


def test_bank_endpoint_accepts_public_https_and_reads_legacy_rows():
    from app.modules.webhooks.models import (
        BankCode,
        BankConfigurationCreate,
        BankConfigurationResponse,
        BankConfigurationUpdate,
    )

    ok = BankConfigurationCreate(bank_code=BankCode.BANGE, bank_name="B",
                                 treasury_account_number="1", api_endpoint="https://api.bange.gq/v1")
    assert ok.api_endpoint == "https://api.bange.gq/v1"
    assert BankConfigurationUpdate(api_endpoint="").api_endpoint is None
    # existing inconsistent rows (an e-mail in api_endpoint) still list fine
    now = datetime.now(timezone.utc)
    BankConfigurationResponse(id=1, bank_code=BankCode.BANGE, bank_name="B",
                              treasury_account_number="1", api_endpoint="x@y.z",
                              created_at=now, updated_at=now)


def test_bank_transaction_response_serialises_asyncpg_types():
    from app.modules.webhooks.models import BankTransactionResponse

    r = BankTransactionResponse(id=uuid4(), bank_code="ECOBANK", bank_reference="r",
                                bank_transaction_date=datetime.now(timezone.utc),
                                amount=Decimal("1"), service_payment_id=uuid4(),
                                status="disputed", raw_data='{"a": 1}',
                                created_at=datetime.now(timezone.utc))
    assert isinstance(r.id, str) and r.raw_data == {"a": 1}


# ============================================================ review queue

def _review_conn(event, payment=None, extra_rows=None, vals=None, fetches=None):
    rows = {
        "SELECT service_payment_id FROM payment_gateway_events": {
            "service_payment_id": event.get("service_payment_id")},
        "SELECT * FROM payment_gateway_events WHERE id = $1 FOR UPDATE": event,
        "SELECT * FROM service_payments WHERE id = $1 FOR UPDATE": payment,
    }
    rows.update(extra_rows or {})
    return FakeConn(rows=rows, vals=vals, fetches=fetches)


def _review_event(reason="late_payment", **kw):
    ev = {"id": uuid4(), "outcome": "review", "resolved_at": None, "review_reason": reason,
          "provider": "ECOBANK", "provider_reference": "TX-1", "source": "webhook",
          "amount": Decimal("50000"), "currency": "XAF", "bank_transaction_id": uuid4(),
          "service_payment_id": uuid4()}
    ev.update(kw)
    return ev


def test_resolution_requires_a_justification():
    with pytest.raises(ReviewError, match="JUSTIFICATION_REQUIRED"):
        run(GRS.resolve_review(FakeConn(), uuid4(), "apply", "short", uuid4()))
    with pytest.raises(ReviewError, match="INVALID_RESOLUTION"):
        run(GRS.resolve_review(FakeConn(), uuid4(), "delete", "x" * 20, uuid4()))


def test_resolved_review_cannot_be_resolved_twice():
    ev = _review_event(resolved_at=datetime.now(timezone.utc))
    with pytest.raises(ReviewError, match="REVIEW_ALREADY_RESOLVED"):
        run(GRS.resolve_review(_review_conn(ev), ev["id"], "refund_required", "x" * 20, uuid4()))


def test_apply_only_for_late_payment(spy):
    ev = _review_event(reason="amount_mismatch")
    p = _payment(status="processing")
    with pytest.raises(ReviewError, match="APPLY_ONLY_FOR_LATE_PAYMENT"):
        run(GRS.resolve_review(_review_conn(ev, p), ev["id"], "apply", "x" * 20, uuid4()))


def test_apply_refused_when_obligations_paid_since(spy):
    ev = _review_event()
    p = _payment(status="cancelled", fee_type="tesoro")
    alloc = {"obligation_id": uuid4(), "amount": Decimal("50000"), "penalty_amount": Decimal("0"),
             "installment_id": None, "ob_status": "paid", "ob_payment": uuid4(),
             "ob_amount": Decimal("50000"), "ob_penalty": Decimal("0"), "amount_paid": Decimal("50000")}
    conn = _review_conn(ev, p, fetches={"FROM payment_allocations pa\n                JOIN license_obligations lo ON lo.id = pa.obligation_id\n                WHERE pa.payment_id = $1 AND pa.applied_at IS NULL": [alloc]})
    with pytest.raises(ReviewError, match="OBLIGATIONS_PAID_OR_TAKEN_SINCE"):
        run(GRS.resolve_review(conn, ev["id"], "apply", "x" * 20, uuid4()))
    assert not spy["completed"]


def test_apply_refused_for_legacy_licence_payment(spy):
    ev = _review_event()
    p = _payment(status="cancelled", fee_type="tesoro")
    with pytest.raises(ReviewError, match="LEGACY_PAYMENT_NOT_REAPPLICABLE"):
        run(GRS.resolve_review(_review_conn(ev, p), ev["id"], "apply", "x" * 20, uuid4()))


def test_apply_reattaches_and_completes_late_payment(spy):
    ev = _review_event()
    p = _payment(status="cancelled", fee_type="tesoro")
    ob = uuid4()
    alloc = {"obligation_id": ob, "amount": Decimal("50000"), "penalty_amount": Decimal("0"),
             "installment_id": None, "ob_status": "pending", "ob_payment": None,
             "ob_amount": Decimal("50000"), "ob_penalty": Decimal("0"), "amount_paid": Decimal("0")}
    conn = _review_conn(ev, p, fetches={"WHERE pa.payment_id = $1 AND pa.applied_at IS NULL": [alloc]})
    res = run(GRS.resolve_review(conn, ev["id"], "apply", "Pago confirmado por la banca", uuid4()))
    assert res["resolution"] == "applied"
    assert spy["completed"] and spy["completed"][0][0] == p["id"]
    reattach = next(a for k, s, a in conn.sql if "SET status = 'payment_pending', payment_id = $2" in s)
    assert reattach[0] == [ob]
    assert spy["effects"] == [p["id"]] and spy["tx_at_effects"][-1] == "commit"


def test_apply_refused_when_request_paid_since(spy):
    ev = _review_event()
    p = _payment(status="cancelled")
    conn = _review_conn(ev, p, extra_rows={"SELECT status, payment_status FROM service_requests": {
        "status": "PAID", "payment_status": "completed"}}, vals={"SELECT EXISTS": True})
    with pytest.raises(ReviewError, match="REQUEST_PAID_OR_CLOSED_SINCE"):
        run(GRS.resolve_review(conn, ev["id"], "apply", "x" * 20, uuid4()))


def test_refund_disputes_credit_and_cancels_open_payment(spy):
    ev = _review_event(reason="amount_mismatch")
    p = _payment(status="processing")
    conn = _review_conn(ev, p)
    res = run(GRS.resolve_review(conn, ev["id"], "refund_required", "Importe distinto, devolver", uuid4()))
    assert res["resolution"] == "refund_required"
    assert any("SET status = 'disputed'" in s for _k, s, _a in conn.sql)
    assert spy["released"] == [(p["id"], "cancelled", "gateway_review_refund")]


@pytest.mark.parametrize("payment,bt,err", [
    ({"status": "processing"}, {}, "PAYMENT_NOT_COMPLETED"),
    ({"bank_transaction_id": uuid4()}, {}, "PAYMENT_ALREADY_LINKED"),
    ({}, {"amount": Decimal("1")}, "AMOUNT_MISMATCH"),
    ({}, {"currency": "EUR"}, "CURRENCY_MISMATCH"),
    ({}, {"status": "reconciled"}, "BANK_TRANSACTION_ALREADY_RECONCILED"),
])
def test_link_is_guarded(payment, bt, err):
    p = _payment(status="completed")
    p.update(payment)
    row = {"id": uuid4(), "status": "unreconciled", "amount": Decimal("50000"), "currency": "XAF"}
    row.update(bt)
    conn = FakeConn(rows={"FROM bank_transactions WHERE id = $1 FOR UPDATE": row})
    with pytest.raises(ReviewError, match=err):
        run(GRS.link_bank_transaction(conn, row["id"], p, uuid4()))


def test_link_closes_open_review_on_the_credit():
    p = _payment(status="completed")
    row = {"id": uuid4(), "status": "unreconciled", "amount": Decimal("50000"), "currency": "XAF"}
    conn = FakeConn(rows={"FROM bank_transactions WHERE id = $1 FOR UPDATE": row,
                          "UPDATE bank_transactions": {**row, "status": "reconciled"}})
    run(GRS.link_bank_transaction(conn, row["id"], p, uuid4()))
    assert any("resolution = 'linked'" in s for _k, s, _a in conn.sql)


def test_review_routes_permissions_and_order():
    src = _src("modules/webhooks/api/webhook_routes.py")
    lst = src[src.index('@router.get("/transactions/review")'):]
    assert 'permission_required("treasury.view_reconciliation")' in lst[:1500]
    res = src[src.index('@router.post("/transactions/review/{event_id}/resolve")'):]
    assert 'permission_required("treasury.reconcile")' in res[:1500]
    # the literal route must be declared before /transactions/{transaction_id}
    assert src.index('"/transactions/review"') < src.index('"/transactions/{transaction_id}"')
    manual = src[src.index('@router.post("/transactions/reconcile"'):]
    assert "link_bank_transaction" in manual[:2500] and "repository.reconcile" not in src


# ============================================================ sweep / scheduler / notifications

def test_sweep_job_registered_every_15_min_single_instance():
    src = _src("core/scheduler.py")
    i = src.index('"gateway-payment-sweep"')
    assert "900" in src[i:i + 120]
    body = src[src.index("async def _gateway_payment_sweep"):]
    assert "pg_try_advisory_lock(hashtext('gateway-payment-sweep'))" in body[:900]
    assert "_process_abandoned_gateway_payments" not in _src("modules/payments/services/payment_sla_service.py")


def test_review_notification_wired():
    from app.core.events import EventType
    from app.modules.communications.handlers import notification_handler as nh

    assert EventType.PAYMENT_REVIEW_REQUIRED.value == "payment.gateway.review_required"
    cfg = nh.EVENT_NOTIFICATION_MAP[EventType.PAYMENT_REVIEW_REQUIRED]
    assert cfg.template_code == "payment_review_required" and cfg.requires_user_prefs is False
    assert "'payment_review_required'" in MIGRATION.read_text(encoding="utf-8")


def test_alert_review_publishes_one_event_per_supervisor(monkeypatch):
    from app.core.events import EventBus

    sent = []
    monkeypatch.setattr(EventBus, "publish_nowait", classmethod(lambda cls, t, p: sent.append(p)))
    conn = FakeConn(fetches={"FROM agent_profiles ap": [
        {"id": uuid4(), "email": "a@x.test", "phone_number": None, "full_name": "A", "preferred_language": None},
        {"id": uuid4(), "email": "b@x.test", "phone_number": None, "full_name": "B", "preferred_language": "fr"},
    ]})
    n = run(GRS.alert_review(conn, {"payment_reference": "SR-1", "provider": "ECOBANK",
                                    "provider_reference": "TX", "amount": "1", "currency": "XAF",
                                    "expected_amount": "2", "review_reason": "amount_mismatch"}))
    assert n == 2 and len(sent) == 2
    assert sent[0]["metadata"]["review_reason"] == "importe distinto del esperado"
    assert "e.code = 'TESORO'" in conn.sql[0][1] and "ap.is_supervisor" in conn.sql[0][1]


def test_migration_355_shape():
    sql = MIGRATION.read_text(encoding="utf-8")
    for needle in (
        "CREATE TABLE IF NOT EXISTS payment_gateway_events",
        "pge_review_pair_check CHECK ((outcome = 'review') = (review_reason IS NOT NULL))",
        "length(btrim(coalesce(resolution_note, ''))) >= 10",
        "ADD COLUMN IF NOT EXISTS gateway_checked_at",
        "idx_pge_open_review",
        "BEGIN;", "COMMIT;",
    ):
        assert needle in sql, needle


def test_oms_agent_email_never_blocks_the_transaction_and_is_escaped(monkeypatch):
    """Gateway completions route obligations inside their transaction: the
    agent e-mail must not hold the licence locks while SMTP answers, and the
    company name (user input) must not inject HTML."""
    from app.modules.communications.services import communication_service as cs
    from app.modules.fiscal_services.services import obligation_routing_service as ors

    sent = []

    class FakeComm:
        def send_communication(self, channel, recipient, subject, content):
            sent.append((subject, content))

    monkeypatch.setattr(cs, "CommunicationService", FakeComm)
    conn = FakeConn(rows={"FROM agent_profiles ap": {"email": "a@x.test", "first_name": "<b>A</b>"}})

    async def scenario():
        await ors.ObligationRoutingService._notify_agent_new_obligation(
            conn, uuid4(), {"id": uuid4(), "fee_type": "tesoro", "amount": 1000},
            {"company_name": "<script>x</script>\nInc"}, "TESORO")
        assert not sent  # returned before the e-mail went out
        await asyncio.gather(*list(ors._PENDING_EMAILS))

    run(scenario())
    subject, body = sent[0]
    assert "<script>" not in body and "&lt;script&gt;" in body and "&lt;b&gt;A" in body
    assert "\n" not in subject
