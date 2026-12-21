"""
F6b — payment method → provider routing, wallet flows (push_request /
payer_initiated), config-driven webhooks, phone normalisation.

No network, no database: fake connections record SQL; HTTP providers are
played by httpx.MockTransport.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app.core.phone import mask_gq_phone, normalize_gq_phone
from app.modules.payments.models.payment import PaymentMethod, PaymentStatus
from app.modules.payments.services.connectors import config_driven as cd
from app.modules.payments.services.connectors import provider_service as ps
from app.modules.payments.services.connectors import routing
from app.modules.payments.services.connectors.profile import ProviderProfile
from app.modules.payments.services.gateways.base import GatewayPaymentResponse, GatewayStatusResponse
from app.modules.payments.services.processors.base import PaymentContext, PaymentInitResult
from app.modules.payments.services.processors.gateway_processor import GatewayProcessor
from app.modules.payments.services.processors.registry import PaymentProcessorRegistry

BACKEND = Path(__file__).resolve().parents[2]
MIGRATION = (BACKEND / "database" / "migrations" / "362_mobile_money_routing.sql").read_text(encoding="utf-8")
SECRET = "muni-webhook-secret"


def run(coro):
    return asyncio.run(coro)


def _src(rel: str) -> str:
    return (BACKEND / "app" / rel).read_text(encoding="utf-8")


class RecConn:
    """Records SQL; answers what the code under test reads."""

    def __init__(self, rows=None, val=None):
        self.sql = []
        self.rows = rows or {}
        self.val = val

    async def execute(self, sql, *args):
        self.sql.append((" ".join(sql.split()), args))
        return "UPDATE 1"

    async def fetchrow(self, sql, *args):
        self.sql.append((" ".join(sql.split()), args))
        for key, row in self.rows.items():
            if key in sql:
                return row
        return None

    async def fetchval(self, sql, *args):
        self.sql.append((" ".join(sql.split()), args))
        return self.val

    async def fetch(self, sql, *args):
        self.sql.append((" ".join(sql.split()), args))
        return []


# ------------------------------------------------------------------ profiles
def _wallet_profile(flow="push_request", **over) -> dict:
    data = {
        "integration": "config_driven", "spec_status": "documented",
        "enabled_environments": ["testing"],
        "base_urls": {"sandbox": "https://sandbox.wallet.example.com"},
        "auth": {"method": "api_key", "header_name": "X-Api-Key"},
        "inbound_signature": {"algorithm": "hmac_sha256", "header": "X-Wallet-Signature",
                              "timestamp_header": "X-Wallet-Timestamp"},
        "notification": {"merchant_reference": "ref", "provider_reference": "txn",
                         "status": "state", "amount": "amount"},
        "status_mapping": {"SUCCESS": "succeeded", "FAILED": "failed", "PENDING": "pending"},
        "requests": {
            "initiate": {"path": "/v1/requests",
                         "body": {"msisdn": "customer_phone", "amount": "amount", "ref": "reference",
                                  "notify": "callback_url"},
                         "response": {"external_id": "id", "status": "state"}},
            "status": {"method": "GET", "path": "/v1/requests/{external_id}",
                       "response": {"status": "state", "amount": "amount"}},
        },
        "capabilities": {"initiate": True, "status": True},
        "flow": flow, "push_timeout_seconds": 180,
        "secrets": {"webhook": "WALLET_WEBHOOK_SECRET", "api_key": "WALLET_API_KEY"},
    }
    data.update(over)
    return data


def _route(code="MUNI_DINERO", flow="push_request", priority=10, **over):
    return routing.ProviderRoute(code, code.title(), priority,
                                 ProviderProfile.model_validate(_wallet_profile(flow=flow, **over)))


# ===================================================================== phone
class TestPhone:
    @pytest.mark.parametrize("raw,expected", [
        ("222123456", "+240222123456"), ("+240 555 12 34 56", "+240555123456"),
        ("00240-551-123456", "+240551123456"), ("240333123456", "+240333123456"),
        ("(222) 123.456", "+240222123456"),
    ])
    def test_valid_numbers_normalised(self, raw, expected):
        assert normalize_gq_phone(raw) == expected

    @pytest.mark.parametrize("raw", [None, "", "22212345", "2221234567", "+33612345678",
                                     "111123456", "+240 111 123 456", "abc", "24222123456"])
    def test_invalid_numbers_refused(self, raw):
        assert normalize_gq_phone(raw) is None

    def test_mask_never_reveals_the_number(self):
        assert mask_gq_phone("+240222123456") == "+240*****3456"
        assert mask_gq_phone(None) == "-" and mask_gq_phone("12") == "***"

    def test_payment_route_no_longer_logs_the_raw_phone(self):
        src = _src("modules/service_requests/api/routes.py")
        assert "phone={body.phone_number}" not in src
        assert "phone={mask_gq_phone(body.phone_number)}" in src
        assert "email={current_user.email}" not in src


# =================================================================== profile
class TestProfileFlows:
    def test_wallet_profiles_validate(self):
        for flow in ("push_request", "redirect"):
            over = {} if flow == "push_request" else {"requests": {
                "initiate": {"path": "/c", "body": {"a": "amount"},
                             "response": {"external_id": "id", "redirect_url": "url"}},
                "status": {"method": "GET", "path": "/s/{external_id}", "response": {"status": "s"}}}}
            assert ProviderProfile.model_validate(_wallet_profile(flow=flow, **over)).flow == flow

    def test_legacy_gateway_is_redirect_only(self):
        with pytest.raises(ValidationError, match="redirect flow"):
            ProviderProfile.model_validate({"integration": "legacy_gateway", "spec_status": "documented",
                                            "flow": "push_request"})

    def test_push_must_send_the_phone(self):
        prof = _wallet_profile()
        prof["requests"]["initiate"]["body"].pop("msisdn")
        with pytest.raises(ValidationError, match="customer_phone"):
            ProviderProfile.model_validate(prof)

    def test_push_needs_status_polling(self):
        with pytest.raises(ValidationError, match="status capability"):
            ProviderProfile.model_validate(_wallet_profile(capabilities={"initiate": True, "status": False}))

    def test_payer_initiated_needs_merchant_code_when_enabled(self):
        with pytest.raises(ValidationError, match="payer_instructions"):
            ProviderProfile.model_validate(_wallet_profile(flow="payer_initiated"))
        p = ProviderProfile.model_validate(_wallet_profile(
            flow="payer_initiated", payer_instructions={"merchant_code": "TESORO01", "ussd_code": "*123#"}))
        assert p.payer_instructions.merchant_code == "TESORO01"

    @pytest.mark.parametrize("bad", [{"merchant_code": "x"}, {"merchant_code": "A B"},
                                     {"merchant_code": "OK1", "ussd_code": "*1;rm#"}])
    def test_payer_instructions_are_strict(self, bad):
        with pytest.raises(ValidationError):
            ProviderProfile.model_validate(_wallet_profile(flow="payer_initiated", payer_instructions=bad))

    def test_redirect_needs_checkout_url_mapping(self):
        with pytest.raises(ValidationError, match="redirect_url"):
            ProviderProfile.model_validate(_wallet_profile(flow="redirect"))

    def test_enabled_config_driven_needs_webhook_secret_name(self):
        with pytest.raises(ValidationError, match="webhook"):
            ProviderProfile.model_validate(_wallet_profile(secrets={"api_key": "WALLET_API_KEY"}))

    @pytest.mark.parametrize("seconds", [59, 901])
    def test_push_timeout_bounded(self, seconds):
        with pytest.raises(ValidationError):
            ProviderProfile.model_validate(_wallet_profile(push_timeout_seconds=seconds))


# ================================================================= migration
class TestMigration362:
    def _seed(self, code):
        m = re.search(rf"\('{code}', '[^']+', jsonb_build_object\((.*?)\)\)", MIGRATION, re.S)
        assert m, code
        return m.group(1)

    @pytest.mark.parametrize("code", ["MUNI_DINERO", "GETESA_MONEY"])
    def test_wallets_declared_but_never_enabled(self, code):
        seed = self._seed(code)
        assert "'spec_status', 'awaiting_participant_spec'" in seed
        assert "'enabled_environments', '[]'::jsonb" in seed
        assert "'initiate', false" in seed
        # The seeded profile validates (what the provider screen reads).
        ProviderProfile.model_validate({
            "integration": "config_driven", "spec_status": "awaiting_participant_spec",
            "flow": "push_request", "push_timeout_seconds": 300, "enabled_environments": [],
            "capabilities": {}, "secrets": {}})

    def test_awaiting_spec_wallet_cannot_be_enabled(self):
        with pytest.raises(ValidationError, match="awaiting_participant_spec"):
            ProviderProfile.model_validate(_wallet_profile(spec_status="awaiting_participant_spec"))

    def test_routes_seed_and_no_default_bank(self):
        for line in ("('mobile_money',  'MUNI_DINERO',  10)", "('mobile_money',  'GETESA_MONEY', 20)",
                     "('card',          'ECOBANK_MPGS', 10)", "('mobile_money',  'SIMULATOR',    99)"):
            assert line in MIGRATION, line
        assert "bange_wallet" not in MIGRATION  # no processor serves it
        assert "CHECK (payment_method NOT IN ('cash', 'check'))" in MIGRATION

    def test_ledger_codes_match_the_code(self):
        from app.modules.payments.services.gateway_reconciliation_service import BANK_TRANSACTION_CODES
        check = re.search(r"CHECK \(bank_code IN \((.*?)\)\)", MIGRATION, re.S).group(1)
        assert set(re.findall(r"'([A-Z_]+)'", check)) == set(BANK_TRANSACTION_CODES)
        assert "SIMULATOR" not in BANK_TRANSACTION_CODES  # fake money never in the ledger

    def test_payment_remembers_its_provider(self):
        assert "ADD COLUMN IF NOT EXISTS gateway_provider VARCHAR(30)" in MIGRATION
        assert "gateway_flow IN ('redirect', 'push_request', 'payer_initiated')" in MIGRATION


# =================================================================== routing
@pytest.fixture
def routes_db(monkeypatch):
    """Route rows + readiness controlled per test."""
    state = {"rows": [], "ready": set()}

    async def all_routes(conn):
        return state["rows"]

    monkeypatch.setattr(routing, "_all_routes", all_routes)
    monkeypatch.setattr(ps, "provider_ready", lambda code, profile, registry=None: code in state["ready"])

    def add(method, code, priority, flow="push_request", active=True, **over):
        prof = _wallet_profile(flow=flow, **over) if flow != "redirect" else {
            "integration": "legacy_gateway", "spec_status": "documented", "flow": "redirect"}
        state["rows"].append({"payment_method": method, "provider_code": code, "priority": priority,
                              "is_active": active, "name": code.title(), "profile": prof})
    state["add"] = add
    return state


class TestResolveRoutes:
    def test_no_ready_provider(self, routes_db):
        routes_db["add"]("mobile_money", "MUNI_DINERO", 10)
        with pytest.raises(routing.RoutingError, match="METHOD_NOT_AVAILABLE"):
            run(routing.resolve_routes(None, "mobile_money", None))

    def test_single_wallet_is_used(self, routes_db):
        routes_db["add"]("mobile_money", "MUNI_DINERO", 10)
        routes_db["ready"].add("MUNI_DINERO")
        assert [r.code for r in run(routing.resolve_routes(None, "mobile_money", None))] == ["MUNI_DINERO"]

    def test_two_wallets_the_payer_must_choose(self, routes_db):
        routes_db["add"]("mobile_money", "MUNI_DINERO", 10)
        routes_db["add"]("mobile_money", "GETESA_MONEY", 20)
        routes_db["ready"].update({"MUNI_DINERO", "GETESA_MONEY"})
        with pytest.raises(routing.RoutingError, match="PROVIDER_REQUIRED"):
            run(routing.resolve_routes(None, "mobile_money", None))
        chosen = run(routing.resolve_routes(None, "mobile_money", "getesa_money"))
        assert [r.code for r in chosen] == ["GETESA_MONEY"]

    def test_chosen_provider_must_be_ready(self, routes_db):
        routes_db["add"]("mobile_money", "MUNI_DINERO", 10)
        routes_db["add"]("mobile_money", "GETESA_MONEY", 20)
        routes_db["ready"].add("MUNI_DINERO")
        with pytest.raises(routing.RoutingError, match="PROVIDER_NOT_AVAILABLE"):
            run(routing.resolve_routes(None, "mobile_money", "GETESA_MONEY"))

    def test_bank_checkouts_keep_fallbacks_in_priority_order(self, routes_db):
        routes_db["add"]("card", "ECOBANK", 20, flow="redirect")
        routes_db["add"]("card", "ECOBANK_MPGS", 10, flow="redirect")
        routes_db["add"]("card", "BANGE", 30, flow="redirect", active=False)
        routes_db["ready"].update({"ECOBANK", "ECOBANK_MPGS", "BANGE"})
        routes_db["rows"].sort(key=lambda r: r["priority"])
        assert [r.code for r in run(routing.resolve_routes(None, "card", None))] == ["ECOBANK_MPGS", "ECOBANK"]

    def test_invalid_profile_is_never_used(self, routes_db):
        routes_db["rows"].append({"payment_method": "card", "provider_code": "BROKEN", "priority": 1,
                                  "is_active": True, "name": "x", "profile": {"integration": "nope"}})
        routes_db["ready"].add("BROKEN")
        assert run(routing.ready_routes(None, "card")) == []

    def test_methods_info_offers_the_wallet_choice(self, routes_db):
        routes_db["add"]("mobile_money", "MUNI_DINERO", 10)
        routes_db["add"]("mobile_money", "GETESA_MONEY", 20)
        routes_db["ready"].update({"MUNI_DINERO", "GETESA_MONEY"})
        reg = _registry()
        mm = [m for m in run(ps.citizen_methods_info(None, reg)) if m["code"] == "mobile_money"][0]
        assert mm["requires_provider_choice"] and mm["requires_phone"] and not mm["requires_redirect"]
        assert [p["code"] for p in mm["providers"]] == ["MUNI_DINERO", "GETESA_MONEY"]
        assert mm["providers"][0]["push_timeout_seconds"] == 180
        assert mm["bank_code"] is None


def _registry():
    class Reg(PaymentProcessorRegistry):
        def __init__(self):
            self._processors = {PaymentMethod.CASH: object(), PaymentMethod.CHECK: object()}
            self._gateways = {}
    return Reg()


def _ctx(method=PaymentMethod.MOBILE_MONEY, phone="222123456", provider=None):
    return PaymentContext(service_request_id=str(uuid4()), user_id=str(uuid4()),
                          amount=Decimal("15000"), payment_method=method, user_phone=phone,
                          provider_code=provider, reference_number="REF-1")


class _FakeProc:
    def __init__(self, ok=True, error=None):
        self.ok, self.error, self.calls = ok, error, []

    async def initiate(self, db, ctx):
        self.calls.append(ctx)
        return PaymentInitResult(success=self.ok, payment_id=str(uuid4()), error=self.error,
                                 status=PaymentStatus.PROCESSING if self.ok else PaymentStatus.FAILED)


class TestRegistryInitiation:
    def _patch(self, monkeypatch, routes, procs):
        async def resolve(conn, method, provider_code, registry=None):
            return routes
        monkeypatch.setattr(routing, "resolve_routes", resolve)
        monkeypatch.setattr(routing, "build_route_processor", lambda route, reg: (procs[route.code], route.code))

    def test_bank_checkout_falls_back_to_next_ready_provider(self, monkeypatch):
        a, b = _FakeProc(ok=False, error="down"), _FakeProc()
        self._patch(monkeypatch, [_route("ECOBANK_MPGS", flow="redirect", requests={
            "initiate": {"path": "/c", "body": {"a": "amount"},
                         "response": {"external_id": "id", "redirect_url": "u"}},
            "status": {"method": "GET", "path": "/s", "response": {"status": "s"}}}),
            _route("ECOBANK", flow="redirect", requests={
                "initiate": {"path": "/c", "body": {"a": "amount"},
                             "response": {"external_id": "id", "redirect_url": "u"}},
                "status": {"method": "GET", "path": "/s", "response": {"status": "s"}}})],
            {"ECOBANK_MPGS": a, "ECOBANK": b})
        conn = RecConn()
        res = run(_registry().initiate_payment(conn, _ctx(PaymentMethod.CARD)))
        assert res.success and len(a.calls) == 1 and len(b.calls) == 1
        recorded = [args for sql, args in conn.sql if "SET gateway_provider" in sql]
        assert [r[1:] for r in recorded] == [("ECOBANK_MPGS", "redirect"), ("ECOBANK", "redirect")]

    def test_wallet_never_falls_back_to_another_wallet(self, monkeypatch):
        a, b = _FakeProc(ok=False, error="insufficient"), _FakeProc()
        self._patch(monkeypatch, [_route("MUNI_DINERO"), _route("GETESA_MONEY")],
                    {"MUNI_DINERO": a, "GETESA_MONEY": b})
        res = run(_registry().initiate_payment(RecConn(), _ctx()))
        assert not res.success and not b.calls

    def test_routing_refusal_is_a_clean_result(self, monkeypatch):
        async def resolve(conn, method, provider_code, registry=None):
            raise routing.RoutingError("PROVIDER_REQUIRED")
        monkeypatch.setattr(routing, "resolve_routes", resolve)
        res = run(_registry().initiate_payment(RecConn(), _ctx()))
        assert (res.success, res.error) == (False, "PROVIDER_REQUIRED")
        assert "monedero" in res.message_es

    def test_manual_methods_bypass_routing(self, monkeypatch):
        manual = _FakeProc()
        reg = _registry()
        reg._processors[PaymentMethod.CASH] = manual

        async def boom(*a, **k):
            raise AssertionError("routing must not be consulted for cash")
        monkeypatch.setattr(routing, "resolve_routes", boom)
        assert run(reg.initiate_payment(RecConn(), _ctx(PaymentMethod.CASH))).success
        assert len(manual.calls) == 1

    def test_provider_choice_reaches_the_router(self, monkeypatch):
        seen = {}

        async def resolve(conn, method, provider_code, registry=None):
            seen["code"] = provider_code
            raise routing.RoutingError("PROVIDER_NOT_AVAILABLE")
        monkeypatch.setattr(routing, "resolve_routes", resolve)
        run(_registry().initiate_payment(RecConn(), _ctx(provider="GETESA_MONEY")))
        assert seen["code"] == "GETESA_MONEY"


# ============================================================ processor flows
class _FakeGateway:
    bank_code = "MUNI_DINERO"
    bank_name = "Muni"

    def __init__(self, redirect_url=None, status="pending", error=None):
        self.requests = []
        self.redirect_url, self.status, self.error = redirect_url, status, error
        self.cancelled = []

    def get_webhook_routing_code(self):
        return "MUNI_DINERO"

    async def create_payment(self, req):
        self.requests.append(req)
        return GatewayPaymentResponse(success=True, external_id="MD-1", redirect_url=self.redirect_url)

    async def verify_payment(self, ref):
        return GatewayStatusResponse(external_id=ref, status=self.status, error=self.error)

    async def cancel_payment(self, ref, reason=""):
        self.cancelled.append(ref)
        return True


@pytest.fixture
def no_events(monkeypatch):
    from app.modules.payments.services.processors import gateway_processor as gp
    monkeypatch.setattr(gp.EventBus, "publish_nowait", lambda *a, **k: None)


class TestProcessorFlows:
    def test_push_request_waits_for_phone_approval(self, no_events):
        gw = _FakeGateway()
        ctx = _ctx(phone="+240 555 123 456")
        ctx.route = _route()
        conn = RecConn()
        before = datetime.now(timezone.utc)
        res = run(GatewayProcessor(gw).initiate(conn, ctx))
        assert res.success and res.action_type == "wait_confirmation" and res.redirect_url is None
        assert gw.requests[0].customer_phone == "+240555123456"
        assert res.metadata["payer_phone_masked"] == "+240*****3456"
        assert before + timedelta(seconds=175) < res.expires_at < before + timedelta(seconds=190)
        stored = [args for sql, args in conn.sql if "SET gateway_transaction_id" in sql][0]
        assert stored[2] == res.expires_at

    @pytest.mark.parametrize("phone", [None, "12345", "+33612345678"])
    def test_push_with_invalid_phone_creates_nothing(self, phone, no_events):
        gw = _FakeGateway()
        ctx = _ctx(phone=phone)
        ctx.route = _route()
        conn = RecConn()
        res = run(GatewayProcessor(gw).initiate(conn, ctx))
        assert (res.success, res.error, res.payment_id) == (False, "PHONE_INVALID", "")
        assert not conn.sql and not gw.requests

    def test_payer_initiated_returns_merchant_code_and_reference(self, no_events):
        ctx = _ctx(phone=None)
        ctx.route = _route(flow="payer_initiated",
                           payer_instructions={"merchant_code": "TESORO01", "ussd_code": "*144#"})
        res = run(GatewayProcessor(_FakeGateway()).initiate(RecConn(), ctx))
        assert res.action_type == "payer_instructions" and res.redirect_url is None
        assert (res.metadata["merchant_code"], res.metadata["ussd_code"]) == ("TESORO01", "*144#")
        assert res.metadata["payment_reference"].startswith("SR-")

    def test_redirect_without_checkout_url_fails_the_payment(self, no_events, monkeypatch):
        from app.modules.payments.services import gateway_reconciliation_service as grs
        failed = []

        async def fail(cls, conn, pid, status, reason):
            failed.append((pid, status))
            return True
        monkeypatch.setattr(grs.GatewayReconciliationService, "fail_payment", classmethod(fail))
        res = run(GatewayProcessor(_FakeGateway(redirect_url=None)).initiate(RecConn(), _ctx()))
        assert (res.success, res.error) == (False, "NO_CHECKOUT_URL") and failed[0][1] == "failed"

    def test_instructions_contract(self):
        from app.modules.payments.models.routing import instructions_from
        r = PaymentInitResult(success=True, payment_id="p", metadata={
            "flow": "push_request", "payment_reference": "SR-1", "payer_phone_masked": "+240*****3456"})
        assert instructions_from(r).model_dump() == {
            "flow": "push_request", "payment_reference": "SR-1", "payer_phone_masked": "+240*****3456",
            "merchant_code": None, "ussd_code": None}
        assert instructions_from(PaymentInitResult(success=True, payment_id="p",
                                                   metadata={"flow": "redirect"})) is None


class TestPushExpiry:
    def _payment(self, minutes_ago_deadline):
        return {"id": uuid4(), "status": "processing", "gateway_flow": "push_request",
                "gateway_transaction_id": "MD-1", "total_amount": Decimal("15000"), "currency": "XAF",
                "expires_at": datetime.now(timezone.utc) - timedelta(minutes=minutes_ago_deadline)}

    def _run(self, monkeypatch, payment, gw):
        from app.modules.payments.services import gateway_reconciliation_service as grs
        cancelled = []

        async def apply(cls, conn, p, provider, st):
            return None

        async def fail(cls, conn, pid, status, reason):
            cancelled.append((status, reason))
            return True
        monkeypatch.setattr(grs.GatewayReconciliationService, "apply_status_check", classmethod(apply))
        monkeypatch.setattr(grs.GatewayReconciliationService, "fail_payment", classmethod(fail))
        conn = RecConn(rows={"FROM service_payments": payment})
        return run(GatewayProcessor(gw).check_status(conn, str(payment["id"]))), cancelled

    def test_expired_and_still_open_is_cancelled(self, monkeypatch):
        res, cancelled = self._run(monkeypatch, self._payment(1), _FakeGateway(status="pending"))
        assert res.status == PaymentStatus.CANCELLED and cancelled == [("cancelled", "gateway_cancelled")]

    def test_not_yet_expired_keeps_waiting(self, monkeypatch):
        res, cancelled = self._run(monkeypatch, self._payment(-2), _FakeGateway(status="pending"))
        assert res.status == PaymentStatus.PROCESSING and not cancelled

    def test_unreachable_provider_never_cancels(self, monkeypatch):
        res, cancelled = self._run(monkeypatch, self._payment(5), _FakeGateway(error="timeout"))
        assert res.error and not cancelled


class TestStatusRefresh:
    def test_throttled_claim_skips_the_provider_call(self, monkeypatch):
        reg = _registry()
        calls = []

        async def check(db, pid, payment_method=None):
            calls.append(pid)
        monkeypatch.setattr(reg, "check_status", check)
        row = {"id": uuid4(), "status": "processing", "gateway_provider": "MUNI_DINERO",
               "gateway_flow": "push_request", "expires_at": None}
        conn = RecConn(rows={"FROM service_payments": row}, val=None)   # claim lost
        assert run(reg.refresh_open_payment(conn, uuid4()))["status"] == "processing"
        assert not calls
        conn.val = row["id"]                                              # claim won
        run(reg.refresh_open_payment(conn, uuid4()))
        assert calls == [str(row["id"])]

    def test_closed_payment_is_not_polled(self):
        conn = RecConn(rows={"FROM service_payments": {"id": uuid4(), "status": "completed",
                                                       "gateway_provider": "X", "gateway_flow": "redirect",
                                                       "expires_at": None}})
        assert run(_registry().refresh_open_payment(conn, uuid4()))["status"] == "completed"
        assert not any("UPDATE" in sql for sql, _ in conn.sql)

    def test_status_follows_the_provider_that_opened_the_payment(self, monkeypatch):
        seen = {}

        async def proc_for(conn, provider_code, registry):
            seen["code"] = provider_code
            return None
        monkeypatch.setattr(routing, "processor_for_payment", proc_for)
        conn = RecConn(rows={"FROM service_payments": {"id": uuid4(), "payment_method": "mobile_money",
                                                       "status": "processing",
                                                       "gateway_provider": "MUNI_DINERO"}})
        res = run(_registry().check_status(conn, str(uuid4())))
        assert seen["code"] == "MUNI_DINERO" and res.error == "PROVIDER_UNAVAILABLE"
        assert res.status == PaymentStatus.PROCESSING  # unverifiable is never "failed"


# ================================================================== webhooks
@pytest.fixture
def wallet_webhook(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.database.connection import get_database
    from app.modules.payments.services import gateway_reconciliation_service as grs
    from app.modules.webhooks.api import webhook_routes as wr

    state = {"events": [], "profile": _wallet_profile()}

    async def process(cls, conn, ev):
        state["events"].append(ev)
        return grs.ReconcileOutcome("completed", event_id=uuid4())

    monkeypatch.setattr(grs.GatewayReconciliationService, "process_event", classmethod(process))
    monkeypatch.setattr(wr.payment_processor_registry, "get_gateway_by_bank_code", lambda code: None)
    monkeypatch.setattr(ps, "_environment", lambda: "testing")
    monkeypatch.setattr(cd, "read_secret", lambda name: SECRET if name == "WALLET_WEBHOOK_SECRET" else None)

    class Conn(RecConn):
        async def fetchrow(self, sql, *args):
            if "FROM payment_providers" in sql and args[0] == "MUNI_DINERO":
                return {"profile": state["profile"]}
            return None

    app = FastAPI()
    app.include_router(wr.router, prefix="/api/v1/webhooks")
    app.dependency_overrides[get_database] = lambda: Conn()
    return TestClient(app), state


def _wallet_signed(payload, secret=SECRET, ts=None):
    body = json.dumps(payload).encode()
    ts = str(int(time.time()) if ts is None else ts)
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return body, {"X-Wallet-Signature": sig, "X-Wallet-Timestamp": ts, "Content-Type": "application/json"}


WALLET_NOTE = {"ref": "SR-20261221-ABCD", "txn": "MD-77", "state": "SUCCESS", "amount": 15000}


class TestConfigDrivenWebhook:
    def test_signed_notification_reaches_reconciliation(self, wallet_webhook):
        client, state = wallet_webhook
        body, headers = _wallet_signed(WALLET_NOTE)
        r = client.post("/api/v1/webhooks/muni_dinero", content=body, headers=headers)
        assert r.status_code == 200 and r.json()["outcome"] == "completed"
        ev = state["events"][0]
        assert (ev.provider, ev.provider_reference, ev.status, ev.amount, ev.source) == \
            ("MUNI_DINERO", "MD-77", "succeeded", 15000, "webhook")
        assert ev.merchant_reference == "SR-20261221-ABCD"

    @pytest.mark.parametrize("mutate", ["secret", "replay", "nosig"])
    def test_forged_or_replayed_notification_refused(self, wallet_webhook, mutate):
        client, state = wallet_webhook
        if mutate == "secret":
            body, headers = _wallet_signed(WALLET_NOTE, secret="attacker")
        elif mutate == "replay":
            body, headers = _wallet_signed(WALLET_NOTE, ts=int(time.time()) - 3600)
        else:
            body, headers = _wallet_signed(WALLET_NOTE)
            headers.pop("X-Wallet-Signature")
        assert client.post("/api/v1/webhooks/muni_dinero", content=body, headers=headers).status_code == 401
        assert not state["events"]

    def test_disabled_provider_is_unknown(self, wallet_webhook):
        client, state = wallet_webhook
        state["profile"] = _wallet_profile(enabled_environments=[])
        body, headers = _wallet_signed(WALLET_NOTE)
        assert client.post("/api/v1/webhooks/muni_dinero", content=body, headers=headers).status_code == 404

    def test_unknown_code_is_404(self, wallet_webhook):
        client, _ = wallet_webhook
        body, headers = _wallet_signed(WALLET_NOTE)
        assert client.post("/api/v1/webhooks/nobody", content=body, headers=headers).status_code == 404

    def test_source_ip_allowlist(self, wallet_webhook):
        client, state = wallet_webhook
        state["profile"] = _wallet_profile(allowed_callback_ips=["198.51.100.0/24"])
        body, headers = _wallet_signed(WALLET_NOTE)
        assert client.post("/api/v1/webhooks/muni_dinero", content=body, headers=headers).status_code == 401


# ============================================================ connector e2e
class TestWalletConnectorEndToEnd:
    def test_push_request_through_connector_gateway(self, monkeypatch, no_events):
        sent = []

        def handler(request: httpx.Request):
            sent.append(json.loads(request.content) if request.content else None)
            if request.method == "POST":
                return httpx.Response(200, json={"id": "MD-9", "state": "PENDING"})
            return httpx.Response(200, json={"state": "SUCCESS", "amount": 15000})

        real = httpx.AsyncClient
        monkeypatch.setattr(cd.httpx, "AsyncClient",
                            lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)}))
        monkeypatch.setattr(cd, "validate_outbound_url", lambda url: url)
        monkeypatch.setattr(cd, "read_secret", lambda name: "k" if name else None)
        route = _route()
        gw = routing.ConnectorGateway(cd.ConfigDrivenConnector("MUNI_DINERO", route.profile, "testing"), "Muni")
        ctx = _ctx(phone="555123456")
        ctx.route = route
        res = run(GatewayProcessor(gw).initiate(RecConn(), ctx))
        assert res.success and res.external_reference == "MD-9" and res.action_type == "wait_confirmation"
        assert sent[0]["msisdn"] == "+240555123456" and sent[0]["amount"] == 15000
        st = run(gw.verify_payment("MD-9"))
        assert (st.status, st.paid, st.amount) == ("succeeded", True, 15000)
        assert gw.verify_webhook_signature(b"{}", "anything") is False  # fail closed

    def test_unreachable_provider_is_an_error_not_a_status(self, monkeypatch):
        def handler(request):
            raise httpx.ConnectError("down")
        real = httpx.AsyncClient
        monkeypatch.setattr(cd.httpx, "AsyncClient",
                            lambda *a, **kw: real(*a, **{**kw, "transport": httpx.MockTransport(handler)}))
        monkeypatch.setattr(cd, "validate_outbound_url", lambda url: url)
        monkeypatch.setattr(cd, "read_secret", lambda name: "k" if name else None)
        gw = routing.ConnectorGateway(cd.ConfigDrivenConnector("MUNI_DINERO", _route().profile, "testing"), "M")
        st = run(gw.verify_payment("MD-9"))
        assert st.error and st.status == "unknown"


# ===================================================================== batch
class TestBatchRouting:
    def _svc(self, monkeypatch, routes, gateways):
        import importlib
        bps = importlib.import_module("app.modules.batch_requests.services.batch_persist_service")

        async def resolve(conn, method, provider_code, registry=None):
            if isinstance(routes, Exception):
                raise routes
            return routes
        monkeypatch.setattr(routing, "resolve_routes", resolve)
        monkeypatch.setattr(routing, "build_route_processor",
                            lambda route, reg: (SimpleNamespace(gateway=gateways[route.code]), route.code))

        async def update_batch(db, batch_id, **kw):
            db.sql.append(("update_batch", tuple(kw.items())))
        monkeypatch.setattr(bps.batch_repository, "update_batch", update_batch)
        return bps.BatchPersistService()

    def _call(self, svc, conn, phone="222123456"):
        return run(svc._initiate_gateway_batch(
            db=conn, batch_id=uuid4(), batch_reference="LOT-1", total_amount=Decimal("30000"),
            currency="XAF", payment_method="mobile_money", provider_code=None, user_email=None,
            user_phone=phone, workflow_code="WF", workflow=None, items_count=2))

    def test_push_batch_links_provider_and_returns_instructions(self, monkeypatch):
        gw = _FakeGateway()
        svc = self._svc(monkeypatch, [_route()], {"MUNI_DINERO": gw})
        conn = RecConn()
        out = self._call(svc, conn)
        assert out["success"] and out["action_type"] == "wait_confirmation" and out["redirect_url"] is None
        assert out["instructions"]["payer_phone_masked"] == "+240*****3456"
        assert gw.requests[0].customer_phone == "+240222123456"
        assert gw.requests[0].callback_url.endswith("/api/v1/webhooks/muni_dinero")
        linked = [args for sql, args in conn.sql if "SET gateway_provider" in sql][0]
        assert linked[1:3] == ("MUNI_DINERO", "push_request")

    def test_batch_push_with_bad_phone_calls_nobody(self, monkeypatch):
        gw = _FakeGateway()
        out = self._call(self._svc(monkeypatch, [_route()], {"MUNI_DINERO": gw}), RecConn(), phone="1")
        assert out == {"success": False, "error": "PHONE_INVALID"} and not gw.requests

    def test_batch_routing_refusal(self, monkeypatch):
        out = self._call(self._svc(monkeypatch, routing.RoutingError("PROVIDER_REQUIRED"), {}), RecConn())
        assert out == {"success": False, "error": "PROVIDER_REQUIRED"}

    def test_batch_no_longer_hardcodes_bange(self):
        src = _src("modules/batch_requests/services/batch_persist_service.py")
        assert "BANGEService" not in src and "/api/v1/webhooks/bange" not in src


# ===================================================================== sweep
class TestSweepAndWiring:
    def test_sweep_expires_push_requests_and_polls_batches_per_batch(self):
        """F3: batch rows are never polled / expired one by one, the sweep
        polls each open batch ONCE (see test_batch_payments_f3)."""
        src = _src("modules/payments/services/gateway_reconciliation_service.py")
        assert "AND sp.batch_id IS NULL" in src
        assert "WHEN sp.gateway_flow = 'push_request' AND sp.expires_at IS NOT NULL" in src
        assert "GROUP BY sp.batch_id" in src and "cls.refresh_batch(conn, b[\"batch_id\"], registry, sweep=True)" in src

    def test_no_env_primary_method_routing_left(self):
        assert "PRIMARY_METHODS" not in _src("modules/payments/services/processors/registry.py")
        assert "PRIMARY_METHODS" not in _src("config.py")

    def test_every_entry_point_forwards_the_wallet_choice(self):
        for rel, needle in [
            ("modules/service_requests/api/routes.py", "provider_code=body.provider_code"),
            ("modules/service_requests/api/wizard_session_routes.py", "provider_code=body.provider_code"),
            ("modules/fiscal_services/api/bundle_workflow_routes.py", "provider_code=body.provider_code"),
            ("modules/fiscal_services/api/license_payment_plan_routes.py", "provider_code=body.provider_code"),
            ("modules/batch_requests/api/batch_routes.py", "provider_code=provider_code"),
        ]:
            assert needle in _src(rel), rel

    def test_method_routes_admin_permissions(self):
        src = _src("modules/payments/api/collection_routes.py")
        get = src[src.index('@router.get("/method-routes")'):src.index('@router.put("/method-routes")')]
        put = src[src.index('@router.put("/method-routes")'):]
        assert 'permission_required("webhook.view")' in get
        assert 'permission_required("treasury.manage_settings")' in put
        assert "invalidate_routes_cache()" in put


class TestLicencePaymentOptions:
    def test_licence_screen_gets_the_routed_methods(self, monkeypatch):
        """The licence payment screen needs the wallet list too (mobile/web report)."""
        from app.modules.fiscal_services.services import licence_payment_service as lps
        from app.modules.fiscal_services.services import bundle_workflow_service as bws
        svc = lps.LicencePaymentService
        lic = {"id": uuid4(), "bundle_id": uuid4(), "fiscal_year": 2026, "status": "pending_payment",
               "processing_mode": "consolidated"}

        async def _a(*a, **k):
            return None
        monkeypatch.setattr(svc, "_bundle", staticmethod(lambda c, b: _ret({})))
        monkeypatch.setattr(svc, "_payable_obligations", staticmethod(lambda c, l: _ret([])))
        monkeypatch.setattr(svc, "_eligibility", staticmethod(
            lambda *a: {"allowed_counts": [], "frequency": "monthly", "eligible": False}))
        monkeypatch.setattr(svc, "collector", staticmethod(lambda c, b: _ret(("TESORO", None))))
        monkeypatch.setattr(svc, "fee_entity_map", staticmethod(lambda c: _ret({})))
        monkeypatch.setattr(svc, "get_active_plan", staticmethod(lambda c, l: _ret(None)))
        monkeypatch.setattr(bws.BundleWorkflowService, "locked_processing_mode",
                            staticmethod(lambda c, l: _ret(False)))
        methods = [{"code": "mobile_money", "requires_provider_choice": True,
                    "providers": [{"code": "MUNI_DINERO"}, {"code": "GETESA_MONEY"}]}]
        monkeypatch.setattr(ps, "citizen_methods_info", lambda conn, reg: _ret(methods))
        conn = RecConn(rows={"FROM commercial_licenses": lic}, val=0)
        out = run(svc.payment_options(conn, lic["id"]))
        assert out["payment_methods"] == methods


async def _ret(value):
    return value


class TestServerSideInstructions:
    """Payer instructions come from the server, never from the URL (anti-phishing)."""

    def _conn(self, profile):
        return RecConn(rows={"FROM payment_providers": {"profile": json.dumps(profile)} if profile else None})

    def test_payer_initiated_uses_the_opening_provider_profile(self):
        prof = _wallet_profile(flow="payer_initiated",
                               payer_instructions={"merchant_code": "TESORO01", "ussd_code": "*144#"})
        out = run(routing.payment_instructions(self._conn(prof), {
            "gateway_flow": "payer_initiated", "gateway_provider": "MUNI_DINERO",
            "payment_reference": "SR-1"}))
        assert out == {"flow": "payer_initiated", "payment_reference": "SR-1", "payer_phone_masked": None,
                       "merchant_code": "TESORO01", "ussd_code": "*144#"}

    def test_push_needs_no_profile_lookup(self):
        conn = self._conn(None)
        out = run(routing.payment_instructions(conn, {"gateway_flow": "push_request",
                                                      "gateway_provider": "MUNI_DINERO",
                                                      "payment_reference": "SR-2"}))
        assert out["flow"] == "push_request" and out["merchant_code"] is None and not conn.sql

    @pytest.mark.parametrize("profile", [None, {"integration": "broken"}])
    def test_unknown_or_invalid_profile_shows_nothing(self, profile):
        out = run(routing.payment_instructions(self._conn(profile), {
            "gateway_flow": "payer_initiated", "gateway_provider": "X", "payment_reference": "SR-3"}))
        assert out is None

    def test_redirect_has_no_instructions(self):
        assert run(routing.payment_instructions(None, {"gateway_flow": "redirect"})) is None

    def test_status_endpoint_serves_them_for_open_payments_only(self):
        src = _src("modules/service_requests/api/routes.py")
        assert "instructions=(await payment_instructions(db, latest)" in src
        assert 'latest["status"] in ("pending", "processing")' in src


class TestBatchWalletContract:
    def test_prepare_payment_returns_the_routed_methods(self):
        src = _src("modules/batch_requests/api/batch_routes.py")
        prep = src[src.index("async def session_prepare_payment"):src.index("async def session_submit_batch")]
        assert 'result["payment_methods"] = await citizen_methods_info(db, payment_processor_registry)' in prep

    def test_routing_refusals_are_client_errors_not_500(self):
        from app.modules.batch_requests.api import batch_routes as br
        from app.modules.batch_requests.services.batch_persist_service import BatchPersistError
        for code, status in [("PHONE_INVALID", 422), ("PROVIDER_REQUIRED", 422),
                             ("METHOD_NOT_AVAILABLE", 409), ("PROVIDER_NOT_AVAILABLE", 409)]:
            assert br._persist_http_error(BatchPersistError("m", code)).status_code == status

    def test_batch_payment_is_refreshed_per_batch_never_per_payment(self, monkeypatch):
        """F3: a batch row refreshes its BATCH (one provider call for all)."""
        reg = _registry()

        async def check(*a, **k):
            raise AssertionError("no provider call without the batch reference")
        seen = []

        async def refresh_batch(db, batch_id):
            seen.append(batch_id)
            return "pending"
        monkeypatch.setattr(reg, "check_status", check)
        monkeypatch.setattr(reg, "refresh_open_batch", refresh_batch)
        row = {"id": uuid4(), "status": "processing", "gateway_provider": "MUNI_DINERO",
               "gateway_flow": "push_request", "expires_at": None, "payment_reference": "B-1",
               "batch_id": uuid4()}
        conn = RecConn(rows={"FROM service_payments": row}, val=row["id"])
        assert run(reg.refresh_open_payment(conn, uuid4()))["status"] == "processing"
        assert seen == [row["batch_id"]]
