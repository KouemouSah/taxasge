"""
Phase F2 — entity bank accounts, collection routing, citizen methods
(2026-12-19, migration 356).

Guarantees:
  - a MOCK account can never pass as real (DB CHECK on the 'MOCK-' prefix),
    is refused / forced inactive in production and is never returned by the
    single resolver for citizen documents;
  - collector + account frozen per payment by a trigger (5 insert paths),
    licence single payments keep the L2 collector, history never moves;
  - entity_collects requires an active collection account;
  - citizens are only offered electronic methods whose provider is ready;
  - the reversement basis reads the frozen collector.
"""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.modules.payments.services import bank_account_service as bas
from app.modules.payments.services.bank_account_service import (
    AccountInput,
    BankAccountError,
    BankAccountService,
    mask_number,
)

BACKEND = Path(__file__).resolve().parents[2]
APP = BACKEND / "app"
MIGRATION = (BACKEND / "database" / "migrations" / "356_entity_bank_accounts_connectors.sql").read_text(encoding="utf-8")


def run(coro):
    return asyncio.run(coro)


def _src(rel):
    return (APP / rel).read_text(encoding="utf-8")


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, answers=None):
        self.answers = answers or {}
        self.sql = []

    def transaction(self):
        return _Tx()

    def _match(self, query):
        self.sql.append(" ".join(query.split()))
        for key, value in self.answers.items():
            if key in query:
                return value(query) if callable(value) else value
        return None

    async def fetchval(self, query, *args):
        return self._match(query)

    async def fetchrow(self, query, *args):
        return self._match(query)

    async def fetch(self, query, *args):
        return self._match(query) or []

    async def execute(self, query, *args):
        self._match(query)
        return "OK"


@pytest.fixture
def prod(monkeypatch):
    monkeypatch.setattr(bas, "_is_production", lambda: True)


@pytest.fixture
def nonprod(monkeypatch):
    monkeypatch.setattr(bas, "_is_production", lambda: False)


def _inp(**over):
    base = dict(entity_code="AYUNTAMIENTO", bank_code="BANGE", label="Cuenta municipal",
                account_number="0123456789")
    base.update(over)
    return AccountInput(**base)


# ----------------------------------------------------------------- masking
class TestMasking:
    def test_real_number_masked(self):
        assert mask_number("GQ7012345678901234") == "•••• 1234"

    def test_mock_shown_as_is(self):
        assert mask_number("MOCK-AYU-BANGE-0001") == "MOCK-AYU-BANGE-0001"

    def test_overview_never_returns_raw_numbers(self, nonprod):
        account = {"id": "1", "entity_code": "TESORO", "bank_code": "BANGE", "label": "T",
                   "account_number": "9876543210", "iban": "GQ70 1111 2222 3333", "currency": "XAF",
                   "accepts_collection": True, "accepts_reversement": False,
                   "is_primary_collection": True, "is_primary_reversement": False, "is_mock": False,
                   "is_active": True, "notes": None, "created_at": None, "updated_at": None,
                   "created_by": None, "updated_by": None, "entity_name": "Tesoro"}
        conn = FakeConn({"FROM entity_bank_accounts a JOIN entities": [account],
                         "SELECT default_payment_collector()": "TESORO",
                         "FROM entities e": [{"code": "TESORO", "name": "Tesoro"}]})
        out = run(BankAccountService.overview(conn))
        flat = repr(out)
        assert "9876543210" not in flat and "1111 2222" not in flat
        assert out["accounts"][0]["account_number_masked"] == "•••• 3210"
        assert out["coverage"][0]["missing_real_account"] is False


# --------------------------------------------------------------- validation
class TestValidation:
    def test_mock_refused_in_production(self, prod):
        with pytest.raises(BankAccountError, match="MOCK_FORBIDDEN_IN_PRODUCTION"):
            BankAccountService._validate(_inp(account_number="MOCK-AYU-BANGE-0002"))

    def test_mock_allowed_outside_production(self, nonprod):
        BankAccountService._validate(_inp(account_number="MOCK-AYU-BANGE-0002"))

    @pytest.mark.parametrize("over,code", [
        ({"bank_code": "PAYPAL"}, "INVALID_BANK"),
        ({"account_number": "12"}, "INVALID_ACCOUNT_NUMBER"),
        ({"accepts_collection": False, "accepts_reversement": False}, "PURPOSE_REQUIRED"),
        ({"is_primary_collection": True, "is_active": False}, "PRIMARY_NEEDS_ACTIVE_PURPOSE"),
        ({"is_primary_reversement": True}, "PRIMARY_NEEDS_ACTIVE_PURPOSE"),
    ])
    def test_refusals(self, nonprod, over, code):
        with pytest.raises(BankAccountError, match=code):
            BankAccountService._validate(_inp(**over))

    def test_reactivating_mock_refused_in_production(self, prod):
        cur = {"id": "a", "entity_code": "AYUNTAMIENTO", "bank_code": "BANGE", "label": "x",
               "account_number": "MOCK-AYU-BANGE-0001", "iban": None, "accepts_collection": True,
               "accepts_reversement": True, "is_primary_collection": False, "is_primary_reversement": False,
               "is_mock": True, "is_active": False, "notes": None}
        conn = FakeConn({"FOR UPDATE": cur})
        with pytest.raises(BankAccountError, match="MOCK_FORBIDDEN_IN_PRODUCTION"):
            run(BankAccountService.update(conn, "a", {"is_active": True}, None))

    def test_number_and_bank_immutable(self, nonprod):
        with pytest.raises(BankAccountError, match="FIELD_NOT_EDITABLE"):
            run(BankAccountService.update(FakeConn(), "a", {"account_number": "1"}, None))

    def test_last_account_of_self_collecting_entity(self, nonprod):
        cur = {"id": "a", "entity_code": "AYUNTAMIENTO", "bank_code": "BANGE", "label": "x",
               "account_number": "0123456789", "iban": None, "accepts_collection": True,
               "accepts_reversement": False, "is_primary_collection": False, "is_primary_reversement": False,
               "is_mock": False, "is_active": True, "notes": None}
        conn = FakeConn({"FOR UPDATE": cur, "SELECT count(*) FROM entity_bank_accounts": 0,
                         "mode = 'entity_collects'": 1})
        with pytest.raises(BankAccountError, match="LAST_ACCOUNT_OF_SELF_COLLECTING_ENTITY"):
            run(BankAccountService.update(conn, "a", {"is_active": False}, None))


# ------------------------------------------------------------------ routing
class TestRouting:
    def test_entity_collects_requires_account(self, nonprod):
        conn = FakeConn({"FROM entities WHERE code": 1, "default_payment_collector": "TESORO",
                         "FROM entity_bank_accounts": None})
        with pytest.raises(BankAccountError, match="ENTITY_HAS_NO_COLLECTION_ACCOUNT"):
            run(BankAccountService.set_routing(conn, "AYUNTAMIENTO", "counter", "entity_collects", None))

    def test_collector_always_collects(self, nonprod):
        conn = FakeConn({"FROM entities WHERE code": 1, "default_payment_collector": "TESORO"})
        with pytest.raises(BankAccountError, match="COLLECTOR_ALWAYS_COLLECTS"):
            run(BankAccountService.set_routing(conn, "TESORO", "counter", "entity_collects", None))

    def test_default_mode_deletes_row(self, nonprod):
        conn = FakeConn({"FROM entities WHERE code": 1, "default_payment_collector": "TESORO"})
        run(BankAccountService.set_routing(conn, "AYUNTAMIENTO", "electronic", "treasury_collects", None))
        assert any(s.startswith("DELETE FROM collection_routing") for s in conn.sql)

    def test_mock_does_not_count_in_production(self):
        src = _src("modules/payments/services/bank_account_service.py")
        assert "(NOT is_mock OR NOT $2)" in src

    @pytest.mark.parametrize("bad", [("counter", "x"), ("phone", "entity_collects")])
    def test_invalid_values(self, nonprod, bad):
        with pytest.raises(BankAccountError):
            run(BankAccountService.set_routing(FakeConn(), "AYUNTAMIENTO", bad[0], bad[1], None))


# --------------------------------------------------------- citizen documents
class TestDocumentResolver:
    def _row(self, **over):
        row = {"bank_code": "BANGE", "account_number": "0123456789", "iban": None, "label": "x",
               "is_mock": False, "is_active": True, "owner_name": "Tesoro Público",
               "bank_name": "BANGE"}
        row.update(over)
        return row

    def test_real_account_returned(self):
        out = run(BankAccountService.document_account(FakeConn({"FROM service_payments sp": self._row()}), "p"))
        assert out["account_number"] == "0123456789" and out["holder"] == "Tesoro Público"

    @pytest.mark.parametrize("over", [{"is_mock": True, "account_number": "MOCK-AYU-BANGE-0001"},
                                      {"account_number": "MOCK-X-1"}, {"is_active": False}])
    def test_mock_or_inactive_never_on_documents(self, over):
        conn = FakeConn({"FROM service_payments sp": self._row(**over)})
        assert run(BankAccountService.document_account(conn, "p")) is None

    def test_slip_uses_the_single_resolver_for_transfers_only(self):
        src = _src("modules/payments/services/payment_slip_service.py")
        assert 'data.get("payment_method") == "bank_transfer"' in src
        assert "BankAccountService.document_account(db, payment_id)" in src
        tpl = _src("modules/payments/templates/payment_slip.html")
        assert "{% if collection_account %}" in tpl
        assert "treasury_account_number" not in tpl


# ----------------------------------------------------------- production guard
class TestProductionGuard:
    def test_noop_outside_production(self, nonprod):
        conn = FakeConn()
        assert run(BankAccountService.enforce_production_mock_guard(conn)) == 0
        assert conn.sql == []

    def test_deactivates_mocks_in_production(self, prod):
        conn = FakeConn({"UPDATE entity_bank_accounts": 3})
        assert run(BankAccountService.enforce_production_mock_guard(conn)) == 3
        assert "WHERE is_mock" in conn.sql[0]

    def test_called_at_startup(self):
        main = _src("main.py")
        assert "enforce_production_mock_guard" in main


# ----------------------------------------------------------------- migration
class TestMigration:
    def test_mock_prefix_check(self):
        assert "CHECK (is_mock = (account_number LIKE 'MOCK-%'))" in MIGRATION

    def test_single_primary_per_entity(self):
        assert "uq_eba_primary_collection" in MIGRATION and "WHERE is_primary_collection" in MIGRATION

    def test_trigger_freezes_paid_payments(self):
        assert "OLD.paid_at IS NOT NULL OR OLD.status::text IN ('completed', 'refunded')" in MIGRATION
        assert "BEFORE INSERT OR UPDATE OF entity_code, payment_method, service_request_id" in MIGRATION

    def test_licence_keeps_l2_collector(self):
        assert "workflow_code = 'BUNDLE_PAYMENT'" in MIGRATION
        assert "Licence single payment (L2 collector)" in MIGRATION

    def test_entity_collects_falls_back_without_account(self):
        assert "v_mode = 'entity_collects' AND entity_collection_account(v_entity) IS NOT NULL" in MIGRATION

    def test_real_accounts_preferred(self):
        assert "ORDER BY is_mock, is_primary_collection DESC" in MIGRATION

    def test_mocks_seeded_for_both_entities_and_five_banks(self):
        assert "WHERE e.code IN ('AYUNTAMIENTO', 'CAMARA_COMERCIO')" in MIGRATION
        assert "('BANGE'), ('CCEIBANK'), ('SGBGE'), ('ECOBANK'), ('BGFI')" in MIGRATION

    def test_data_fixes(self):
        assert "api_endpoint LIKE '%@%'" in MIGRATION and "contact_email" in MIGRATION
        assert "bank_code = 'ECOBANK' AND is_primary" in MIGRATION

    def test_providers_hold_secret_names_only(self):
        assert "'BANGE_WEBHOOK_SECRET'" in MIGRATION
        assert "'spec_status', 'awaiting_participant_spec'" in MIGRATION

    def test_menus(self):
        for href in ("/dashboard/agent/treasury/reconciliation/review",
                     "/dashboard/agent/treasury/settings/accounts",
                     "/dashboard/agent/treasury/settings/providers"):
            assert href in MIGRATION


# ---------------------------------------------------------- citizen methods
class TestCitizenMethods:
    """F6b: electronic methods come from payment_method_routes, shown only
    when the routed provider is READY (enabled + secrets + gateway)."""

    def _registry(self, electronic_gateway_ready: bool):
        from app.modules.payments.models.payment import PaymentMethod
        from app.modules.payments.services.processors.registry import PaymentProcessorRegistry
        gateway = SimpleNamespace(get_webhook_routing_code=lambda: "ECOBANK_MPGS",
                                  is_webhook_configured=lambda: electronic_gateway_ready)
        card = SimpleNamespace(processor_type=SimpleNamespace(value="gateway"), gateway=gateway)

        class Reg(PaymentProcessorRegistry):
            def __init__(self):  # no settings-driven registration in a unit test
                self._processors = {PaymentMethod.CASH: object()}
                self._gateways = {"ECOBANK_MPGS": card}
        return Reg()

    def _run(self, monkeypatch, *, enabled, ready, secret=True, active=True):
        from app.modules.payments.services.connectors import provider_service as ps
        from app.modules.payments.services.connectors import routing
        profile = {
            "integration": "legacy_gateway", "spec_status": "documented",
            "enabled_environments": ["testing"] if enabled else [],
            "secrets": {"webhook": "MPGS_WEBHOOK_SECRET"}}

        async def routes(conn):
            return [{"payment_method": "card", "provider_code": "ECOBANK_MPGS", "priority": 10,
                     "is_active": active, "name": "Ecobank MPGS", "profile": profile}]
        monkeypatch.setattr(routing, "_all_routes", routes)
        monkeypatch.setattr(ps, "_environment", lambda: "testing")
        monkeypatch.setattr(ps, "read_secret", lambda name: "v" if secret else None)
        return run(ps.citizen_methods_info(None, self._registry(ready)))

    def test_ready_provider_shown(self, monkeypatch):
        methods = self._run(monkeypatch, enabled=True, ready=True)
        assert [m["code"] for m in methods] == ["cash", "card"]
        card = methods[1]
        assert card["providers"] == [{"code": "ECOBANK_MPGS", "name": "Ecobank MPGS",
                                      "flow": "redirect", "push_timeout_seconds": None}]
        assert card["requires_redirect"] and not card["requires_phone"]
        assert not card["requires_provider_choice"] and card["bank_code"] == "ECOBANK_MPGS"

    @pytest.mark.parametrize("enabled,ready,secret,active", [
        (False, True, True, True), (True, False, True, True),
        (True, True, False, True), (True, True, True, False)])
    def test_not_ready_hidden(self, monkeypatch, enabled, ready, secret, active):
        methods = self._run(monkeypatch, enabled=enabled, ready=ready, secret=secret, active=active)
        assert [m["code"] for m in methods] == ["cash"]

    def test_route_uses_filter(self):
        assert "citizen_methods_info(db, payment_processor_registry)" in _src("modules/service_requests/api/routes.py")


# ------------------------------------------------------------- routes / misc
class TestRoutesAndBasis:
    def test_permissions(self):
        src = _src("modules/payments/api/collection_routes.py")
        assert src.count('permission_required("treasury.manage_settings")') == 5
        assert 'permission_required("webhook.view")' in src
        assert 'extra="forbid"' in src

    def test_reversement_reads_frozen_collector(self):
        # F3: the basis reads v_payment_shares, whose collector is the frozen one.
        src = _src("modules/payments/services/payment_allocation_service.py")
        assert "FROM v_payment_shares s" in src and "s.collector_entity_code" in src
        mig = (BACKEND / "database" / "migrations" / "363_reversements.sql").read_text(encoding="utf-8")
        assert mig.count("upper(COALESCE(sp.collector_entity_code, sp.entity_code))") == 2

    def test_simulator_never_registered_in_production(self):
        src = _src("modules/payments/services/processors/registry.py")
        assert 'settings.ENVIRONMENT == "production" or not getattr(settings, "PAYMENT_SIMULATOR_ENABLED"' in src
