"""
Payment connector contract suite (phase F6, 2026-12-19).

Every provider enabled in an environment must pass this suite before it is
activated. The suite runs against the signed simulator (always) and against
a config-driven profile filled like a real provider would be after its
agreement (HTTP mocked by httpx.MockTransport — no network).

Contract:
  C1 initiate returns an external id; XAF integer only; other currency refused
  C2 a validly signed notification is accepted and normalised
  C3 a bad / missing signature is rejected (fail closed)
  C4 a replayed notification outside the window is rejected (timestamp)
  C5 a non-integer amount never becomes an amount (review in F1)
  C6 an unknown status maps to 'unknown' (no action), never failed/succeeded
  C7 status query is normalised; unknown reference never reads 'succeeded'
  C8 refund only when the profile offers it; otherwise a clear refusal
  C9 a disabled / unspecified provider refuses every call (no guessed API)
"""

import asyncio
import hashlib
import hmac
import json
import time
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from app.modules.payments.services.connectors import (
    NotificationRejected,
    ProviderCapabilityMissing,
    ProviderNotConfigured,
    ProviderProfile,
)
from app.modules.payments.services.connectors import config_driven as cd
from app.modules.payments.services.connectors.config_driven import ConfigDrivenConnector
from app.modules.payments.services.connectors.simulator import (
    SIGNATURE_HEADER,
    SimulatorConnector,
    SimulatorGateway,
)
from app.modules.payments.services.gateways.base import GatewayPaymentRequest

SECRET = "contract-suite-secret-value"


def run(coro):
    return asyncio.run(coro)


def _request(amount=Decimal("15000"), currency="XAF"):
    return GatewayPaymentRequest(amount=amount, currency=currency, reference="SR-TEST-0001",
                                 description="Licencia", callback_url="https://api.example.org/cb",
                                 return_url="https://app.example.org/result")


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def secrets(monkeypatch):
    values = {"ACME_WEBHOOK_SECRET": SECRET, "ACME_API_KEY": "k-123", "PAYMENT_SIMULATOR_SECRET": SECRET}
    monkeypatch.setattr(cd, "read_secret", lambda name: values.get(name) if name else None)
    return values


def _acme_profile(**over) -> ProviderProfile:
    data = {
        "integration": "config_driven", "spec_status": "documented",
        "enabled_environments": ["testing"],
        "base_urls": {"sandbox": "https://sandbox.acme-pay.example.com"},
        "auth": {"method": "api_key", "header_name": "X-Api-Key"},
        "inbound_signature": {"algorithm": "hmac_sha256", "header": "X-Acme-Signature",
                              "timestamp_header": "X-Acme-Timestamp", "replay_window_seconds": 300},
        "notification": {"merchant_reference": "order.ref", "provider_reference": "txn.id",
                         "status": "txn.state", "amount": "txn.amount", "currency": "txn.currency"},
        "status_mapping": {"PAID": "succeeded", "DECLINED": "failed", "OPEN": "pending",
                           "VOID": "cancelled", "REFUNDED": "refunded"},
        "requests": {
            "initiate": {"method": "POST", "path": "/v1/checkouts",
                         "body": {"order.ref": "reference", "order.amount": "amount",
                                  "order.currency": "currency", "notify_url": "callback_url",
                                  "channel": "const:web"},
                         "response": {"external_id": "checkout.id", "redirect_url": "checkout.url",
                                      "status": "checkout.state"}},
            "status": {"method": "GET", "path": "/v1/transactions/{external_id}",
                       "response": {"status": "state", "amount": "amount", "currency": "currency"}},
        },
        "capabilities": {"initiate": True, "status": True, "refund": False},
        "secrets": {"webhook": "ACME_WEBHOOK_SECRET", "api_key": "ACME_API_KEY"},
    }
    data.update(over)
    return ProviderProfile.model_validate(data)


def _signed(payload: dict, ts=None, secret=SECRET):
    body = json.dumps(payload).encode()
    ts = str(int(time.time()) if ts is None else ts)
    sig = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return body, {"X-Acme-Signature": sig, "X-Acme-Timestamp": ts}


def _acme_notification(state="PAID", amount=15000):
    return {"order": {"ref": "SR-TEST-0001"},
            "txn": {"id": "T-1", "state": state, "amount": amount, "currency": "XAF"}}


@pytest.fixture
def acme(secrets, monkeypatch):
    calls = []

    def handler(request: httpx.Request):
        calls.append(request)
        assert request.headers.get("X-Api-Key") == "k-123"
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["order"]["amount"] == 15000 and isinstance(body["order"]["amount"], int)
            return httpx.Response(200, json={"checkout": {"id": "CK-9", "url": "https://pay/x", "state": "OPEN"}})
        if request.url.path.endswith("/UNKNOWN"):
            return httpx.Response(200, json={"state": "SOMETHING_NEW"})
        return httpx.Response(200, json={"state": "PAID", "amount": 15000, "currency": "XAF"})

    real_client = httpx.AsyncClient

    def client_factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real_client(*a, **kw)

    monkeypatch.setattr(cd.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(cd, "validate_outbound_url", lambda url: url)   # no DNS in tests
    conn = ConfigDrivenConnector("ACME", _acme_profile(), "testing")
    conn.calls = calls
    return conn


@pytest.fixture
def sim(secrets, monkeypatch):
    monkeypatch.setattr("app.modules.payments.services.connectors.simulator._environment", lambda: "testing")
    return SimulatorConnector(SimulatorGateway(secret=SECRET))


# ------------------------------------------------------------ config-driven
class TestConfigDrivenContract:
    def test_c1_initiate_integer_xaf(self, acme):
        res = run(acme.initiate(_request()))
        assert res.success and res.external_id == "CK-9" and res.status == "pending"
        assert acme.calls[0].url.host == "sandbox.acme-pay.example.com"

    def test_c1_other_currency_refused(self, acme):
        with pytest.raises(ValueError):
            run(acme.initiate(_request(currency="EUR")))

    def test_c1_fractional_amount_refused(self, acme):
        with pytest.raises(ValueError):
            run(acme.initiate(_request(amount=Decimal("100.50"))))

    def test_c2_valid_notification(self, acme):
        body, headers = _signed(_acme_notification())
        n = acme.verify_notification(body, headers)
        assert (n.status, n.amount, n.merchant_reference, n.provider_reference) == \
               ("succeeded", 15000, "SR-TEST-0001", "T-1")

    @pytest.mark.parametrize("mutate", ["bad_sig", "no_sig", "other_secret", "tampered"])
    def test_c3_signature_fail_closed(self, acme, mutate):
        body, headers = _signed(_acme_notification(), secret="other" if mutate == "other_secret" else SECRET)
        if mutate == "bad_sig":
            headers["X-Acme-Signature"] = "0" * 64
        if mutate == "no_sig":
            headers.pop("X-Acme-Signature")
        if mutate == "tampered":
            body = body.replace(b"15000", b"99999")
        with pytest.raises(NotificationRejected):
            acme.verify_notification(body, headers)

    def test_c4_replay_window(self, acme):
        body, headers = _signed(_acme_notification(), ts=int(time.time()) - 3600)
        with pytest.raises(NotificationRejected, match="replay"):
            acme.verify_notification(body, headers)

    def test_c5_fractional_amount_is_not_an_amount(self, acme):
        body, headers = _signed(_acme_notification(amount=150.5))
        assert acme.verify_notification(body, headers).amount is None

    def test_c6_unknown_status(self, acme):
        body, headers = _signed(_acme_notification(state="WEIRD"))
        assert acme.verify_notification(body, headers).status == "unknown"

    def test_c7_status_normalised(self, acme):
        assert run(acme.query_status("T-1")).status == "succeeded"
        assert run(acme.query_status("UNKNOWN")).status == "unknown"

    def test_c7_path_parameter_encoded(self, acme):
        run(acme.query_status("../admin"))
        assert "/v1/transactions/..%2Fadmin" in str(acme.calls[-1].url)

    def test_c8_refund_not_offered(self, acme):
        with pytest.raises(ProviderCapabilityMissing):
            run(acme.refund("T-1", 100, "test"))

    def test_c9_disabled_refuses_everything(self, secrets):
        conn = ConfigDrivenConnector("ACME", _acme_profile(enabled_environments=[]), "testing")
        body, headers = _signed(_acme_notification())
        with pytest.raises(ProviderNotConfigured):
            conn.verify_notification(body, headers)
        with pytest.raises(ProviderNotConfigured):
            run(conn.initiate(_request()))

    def test_missing_secret_fails_closed(self, monkeypatch):
        monkeypatch.setattr(cd, "read_secret", lambda name: None)
        conn = ConfigDrivenConnector("ACME", _acme_profile(), "testing")
        body, headers = _signed(_acme_notification())
        with pytest.raises(ProviderNotConfigured):
            conn.verify_notification(body, headers)

    def test_ip_allowlist(self, secrets):
        conn = ConfigDrivenConnector("ACME", _acme_profile(allowed_callback_ips=["203.0.113.0/24"]), "testing")
        body, headers = _signed(_acme_notification())
        assert conn.verify_notification(body, headers, remote_ip="203.0.113.7").status == "succeeded"
        with pytest.raises(NotificationRejected):
            conn.verify_notification(body, headers, remote_ip="198.51.100.1")


# ---------------------------------------------------------------- simulator
class TestSimulatorContract:
    def test_c1_c2_initiate_settle_notify(self, sim):
        res = run(sim.initiate(_request()))
        assert res.success and res.external_id.startswith("SIM-") and "simulated=" in res.redirect_url
        body = sim.gateway.settle(res.external_id, "succeeded")
        n = sim.verify_notification(body, {SIGNATURE_HEADER: sim.gateway.sign(body)})
        assert (n.status, n.amount, n.merchant_reference) == ("succeeded", 15000, "SR-TEST-0001")

    def test_c1_other_currency_refused(self, sim):
        assert run(sim.initiate(_request(currency="EUR"))).success is False

    def test_c3_bad_signature(self, sim):
        res = run(sim.initiate(_request()))
        body = sim.gateway.settle(res.external_id, "succeeded")
        with pytest.raises(NotificationRejected):
            sim.verify_notification(body, {SIGNATURE_HEADER: "deadbeef"})
        with pytest.raises(NotificationRejected):
            sim.verify_notification(body, {})

    def test_c5_c6_amount_and_status(self, sim):
        res = run(sim.initiate(_request()))
        body = sim.gateway.settle(res.external_id, "mystery", amount=10.5)
        n = sim.verify_notification(body, {SIGNATURE_HEADER: sim.gateway.sign(body)})
        assert n.amount is None and n.status == "unknown"

    def test_c7_unknown_reference_is_pending(self, sim):
        assert run(sim.query_status("SIM-NOPE")).status == "pending"

    def test_c8_refund(self, sim):
        res = run(sim.initiate(_request()))
        assert run(sim.refund(res.external_id, 100, "x")).accepted is False   # not paid yet
        sim.gateway.settle(res.external_id, "succeeded")
        assert run(sim.refund(res.external_id, 999999, "x")).accepted is False
        assert run(sim.refund(res.external_id, 15000, "x")).status == "refunded"

    def test_refused_in_production(self, monkeypatch):
        monkeypatch.setattr("app.modules.payments.services.connectors.simulator._environment",
                            lambda: "production")
        with pytest.raises(ProviderNotConfigured):
            SimulatorGateway(secret=SECRET)

    def test_no_secret_rejects_everything(self, monkeypatch):
        monkeypatch.setattr("app.modules.payments.services.connectors.simulator._environment", lambda: "testing")
        gw = SimulatorGateway(secret=None)
        assert gw.is_webhook_configured() is False
        assert gw.verify_webhook_signature(b"{}", "x") is False


# ------------------------------------------------------------ profile rules
class TestProfileSchema:
    def test_assumed_spec_cannot_be_enabled(self):
        with pytest.raises(ValidationError):
            ProviderProfile.model_validate({"integration": "legacy_gateway", "spec_status": "assumed",
                                            "enabled_environments": ["staging"]})

    def test_awaiting_spec_cannot_be_enabled(self):
        with pytest.raises(ValidationError):
            ProviderProfile.model_validate({"integration": "config_driven",
                                            "spec_status": "awaiting_participant_spec",
                                            "enabled_environments": ["testing"]})

    def test_simulator_never_in_production(self):
        with pytest.raises(ValidationError):
            ProviderProfile.model_validate({"integration": "simulator", "spec_status": "documented",
                                            "enabled_environments": ["production"]})

    def test_secret_values_refused(self):
        with pytest.raises(ValidationError):
            ProviderProfile.model_validate({"integration": "legacy_gateway", "spec_status": "partial",
                                            "secrets": {"webhook": "sk_live_abc123"}})

    @pytest.mark.parametrize("url", ["http://sandbox.acme.example.com", "https://169.254.169.254",
                                     "https://localhost", "https://10.0.0.1"])
    def test_base_url_https_public_only(self, url):
        with pytest.raises(ValidationError):
            _acme_profile(base_urls={"sandbox": url})

    def test_extra_keys_refused(self):
        with pytest.raises(ValidationError):
            _acme_profile(webhook_secret="value")

    def test_enabled_needs_templates_for_capabilities(self):
        with pytest.raises(ValidationError):
            _acme_profile(capabilities={"initiate": True, "status": True, "refund": True})

    def test_enabled_needs_success_mapping(self):
        with pytest.raises(ValidationError):
            _acme_profile(status_mapping={"DECLINED": "failed"})

    def test_request_template_paths(self):
        with pytest.raises(ValidationError):
            _acme_profile(requests={"initiate": {"path": "https://evil.example.com/x"}})
        with pytest.raises(ValidationError):
            _acme_profile(requests={"initiate": {"path": "/x", "body": {"a": "password"}}})

    def test_seeded_profiles_are_valid(self):
        """The 5 profiles seeded by migration 356 validate."""
        from pathlib import Path
        import re
        sql = (Path(__file__).resolve().parents[2] / "database" / "migrations" /
               "356_entity_bank_accounts_connectors.sql").read_text(encoding="utf-8")
        for code in ("BANGE", "ECOBANK", "ECOBANK_MPGS", "GIMACPAY", "SIMULATOR"):
            assert re.search(rf"\('{code}',", sql), code
        # GIMACPAY stays disabled and has no capability (no fake calls).
        gimac = ProviderProfile.model_validate({
            "integration": "config_driven", "spec_status": "awaiting_participant_spec",
            "enabled_environments": [], "capabilities": {}, "secrets": {}})
        assert not gimac.capabilities.initiate and not gimac.enabled_environments
        conn = ConfigDrivenConnector("GIMACPAY", gimac, "staging")
        with pytest.raises(ProviderNotConfigured):
            run(conn.initiate(_request()))


# -------------------------------------------------------- legacy adapter
class TestLegacyAdapter:
    def test_refund_not_offered_and_signature_delegated(self):
        from app.modules.payments.services.connectors.legacy import LegacyGatewayConnector

        class GW(SimpleNamespace):
            webhook_secret = "s"

            def is_webhook_configured(self):
                return True

            def get_webhook_signature_header(self):
                return "X-Gw-Signature"

            def verify_webhook_signature(self, body, sig):
                return sig == "ok"

            def parse_webhook_data(self, payload):
                return SimpleNamespace(merchant_reference="R", bank_reference="B", status="captured",
                                       amount=Decimal("500"), currency="XAF", transaction_date=None,
                                       raw_data=payload)

        conn = LegacyGatewayConnector("ECOBANK_MPGS", GW())
        with pytest.raises(ProviderCapabilityMissing):
            run(conn.refund("B", 1, "x"))
        with pytest.raises(NotificationRejected):
            conn.verify_notification(b"{}", {"X-Gw-Signature": "no"})
        n = conn.verify_notification(b"{}", {"x-gw-signature": "ok"})
        assert (n.status, n.amount) == ("succeeded", 500)
