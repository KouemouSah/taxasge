"""
Phase 4d (plan PAYMENTS_SCOPE_VERIFICATION_2026-12-17, phase A) — money paths,
public verification, licence scope, hard-coded secrets, crash fixes.

Every test below fails on the code before this change:
- treasury cash validation/rejection was read-check-write without a state
  guard or transaction: two agents (or a double click) could validate twice
  or validate-then-reject; receipt numbers came from MAX+1 under an advisory
  lock taken outside any transaction, COUNT+1, or random suffixes;
- field reconciliation wrote users.id into a FK to agent_profiles(id) and let
  the collector certify their own cash;
- /verify/{receipt} answered "not found" before checking the token (receipt
  enumeration, no rate limit), resolved validated_by with the wrong key, and
  the certificate response had no discriminator (blank page);
- licence scope failed OPEN (ONRC and any unresolved agent got the global
  view), detail checks ignored fee_type/ministry/processing_mode, and an
  explicit fee_type widened an agent's obligations;
- JWT signing fell back to a key published in this repository;
- SMS used a hard-coded Infobip account host and a DB-stored key;
- analyst/monitoring routes crashed on ``current_user.get``; rebalancing moved
  payment/obligation items it could not handle; the agent photo import never
  resolved.
"""

import contextlib
import inspect
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

APP = Path(__file__).resolve().parents[2] / "app"
BACKEND = Path(__file__).resolve().parents[2]
PACKAGES = Path(__file__).resolve().parents[3]
MIGRATIONS = BACKEND / "database" / "migrations"


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


class FakeConn:
    """Minimal asyncpg stand-in: routes fetch*/execute by SQL substring."""

    def __init__(self, rows=None, vals=None):
        self.rows = rows or {}
        self.vals = vals or {}
        self.executed = []

    @contextlib.asynccontextmanager
    async def _tx(self):
        yield self

    def transaction(self, **_kw):
        return self._tx()

    @staticmethod
    def _match(table, sql):
        for key, value in table.items():
            if key in sql:
                return value(sql) if callable(value) else value
        return None

    async def fetchrow(self, sql, *args):
        return self._match(self.rows, sql)

    async def fetchval(self, sql, *args):
        return self._match(self.vals, sql)

    async def fetch(self, sql, *args):
        return []

    async def execute(self, sql, *args):
        self.executed.append((sql, args))
        return "OK"


# ===================================================== treasury cash payments

def _pending_payment():
    return {
        "id": uuid4(), "workflow_status": "pending_agent_review", "status": "pending",
        "service_request_id": uuid4(), "user_id": uuid4(), "batch_id": None,
    }


@pytest.mark.asyncio
async def test_validate_loses_race_returns_already_processed():
    from app.modules.payments.services.processors.base import ALREADY_PROCESSED
    from app.modules.payments.services.processors.manual_processor import manual_processor

    db = FakeConn(
        rows={
            "SELECT * FROM service_payments": _pending_payment(),
            "FROM users WHERE id": {"email": "x", "preferred_language": "es"},
            "UPDATE service_payments": None,  # another agent won the race
        },
        vals={"SELECT user_id FROM agent_profiles": uuid4()},
    )
    result = await manual_processor.validate_payment(db, str(uuid4()), str(uuid4()))
    assert result.paid is False
    assert result.error_code == ALREADY_PROCESSED
    # Nothing downstream was written for the losing request.
    assert not any("UPDATE service_requests" in sql for sql, _ in db.executed)


def test_state_guard_in_validate_and_reject_updates():
    src = _src("modules/payments/services/processors/manual_processor.py")
    # Phase D: the allowed states are a parameter (supervisors may also clear
    # 'escalated_supervisor'); the default stays pending_agent_review only.
    guarded = re.findall(
        r"WHERE id = \$1::uuid\s+AND workflow_status::text = ANY\(\$\d::text\[\]\)", src
    )
    assert len(guarded) == 2, "validate and reject must both be conditional on the state"
    assert src.count('allowed_statuses: Tuple[str, ...] = ("pending_agent_review",)') == 2


@pytest.mark.asyncio
async def test_reject_loses_race_returns_already_processed():
    from app.modules.payments.services.processors.base import ALREADY_PROCESSED
    from app.modules.payments.services.processors.manual_processor import manual_processor

    db = FakeConn(
        rows={"SELECT * FROM service_payments": _pending_payment(), "UPDATE service_payments": None},
        vals={"SELECT user_id FROM agent_profiles": uuid4()},
    )
    result = await manual_processor.reject_payment(db, str(uuid4()), str(uuid4()), "bad")
    assert result.error_code == ALREADY_PROCESSED


def test_route_maps_concurrent_processing_to_409():
    from app.modules.payments.services.processors.base import ALREADY_PROCESSED
    from app.modules.service_requests.api.admin_routes import _raise_if_concurrent

    with pytest.raises(Exception) as exc:
        _raise_if_concurrent(SimpleNamespace(error_code=ALREADY_PROCESSED))
    assert getattr(exc.value, "status_code", None) == 409
    _raise_if_concurrent(SimpleNamespace(error_code=None))  # no-op


def test_reject_route_does_not_audit_a_failed_rejection():
    src = _src("modules/service_requests/api/admin_routes.py")
    reject = src[src.index("async def reject_payment("):]
    reject = reject[: reject.index("# Publish PAYMENT_CASH_REJECTED event")]
    assert "_raise_if_concurrent(result)" in reject
    assert 'result.status.value != "failed" or result.error_code' in reject
    # Phase D: the audit runs INSIDE the processor's transaction, through the
    # in_tx hook, which the processor only calls after a successful UPDATE.
    hook = reject[reject.index("async def _post_rejection("):reject.index("result = await payment_processor_registry")]
    assert "INSERT INTO payment_validation_audit" in hook
    assert "in_tx=_post_rejection" in reject


# ===================================================== receipt numbering

@pytest.mark.asyncio
async def test_receipt_number_from_atomic_counter():
    from app.modules.payments.services.receipt_service import receipt_service

    db = FakeConn(vals={"receipt_number_counters": 7})
    number = await receipt_service.generate_receipt_number_from_db(db)
    assert number == f"REC-{datetime.now(timezone.utc).year}-000007"


def test_no_other_receipt_number_generator():
    for rel in (
        "modules/payments/services/processors/manual_processor.py",
        "modules/webhooks/api/webhook_routes.py",
        "modules/payments/services/receipt_service.py",
    ):
        src = _src(rel)
        assert "COUNT(*) + 1" not in src, rel
        assert "random.randint" not in src, rel
        assert "MAX(CAST(SUBSTRING(receipt_number" not in src, rel


def test_receipt_counter_migration_seeds_from_existing_receipts():
    sql = (MIGRATIONS / "340_receipt_number_counter.sql").read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS receipt_number_counters" in sql
    assert "ON CONFLICT (year) DO UPDATE" in sql and "GREATEST" in sql


def test_gateway_webhook_completion_is_idempotent_and_uses_real_column():
    src = _src("modules/webhooks/api/webhook_routes.py")
    assert "AND status <> 'completed'" in src
    assert "last_name, dni," not in src  # users has no `dni` column


# ===================================================== field cash reconciliation

@pytest.mark.asyncio
async def test_field_reconciliation_segregation_and_profile_fk(monkeypatch):
    from app.modules.inspections.api import inspection_routes
    from app.modules.inspections.services.inspection_service import InspectionService

    supervisor = SimpleNamespace(id=str(uuid4()))
    profile_id = uuid4()

    async def ctx(db, uid):
        return {"is_supervisor": True, "entity_code": "TESORO", "agent_profile_id": profile_id}

    monkeypatch.setattr(InspectionService, "resolve_inspector_context", staticmethod(ctx))

    # Phase M1: the row is locked with FOR UPDATE OF sp NOWAIT (joined to its
    # inspection for the site scope check); fi_* = NULL means no inspection.
    own = FakeConn(rows={"NOWAIT": {
        "id": uuid4(), "workflow_status": "field_collected", "entity_code": "TESORO",
        "collection_type": "field", "collected_by": supervisor.id,
        "fi_entity_id": None, "fi_location_id": None,
    }})
    with pytest.raises(HTTPException) as exc:
        await inspection_routes.validate_field_reconciliation(uuid4(), db=own, current_user=supervisor, _=None)
    assert exc.value.status_code == 403

    import app.modules.fiscal_services.services.license_service as ls
    import app.modules.inspections.services.inspection_service as isvc

    async def routed(db, pid, **kw):
        return 0

    async def audit(*a, **k):
        return None

    monkeypatch.setattr(ls.LicenseService, "on_payment_completed", staticmethod(routed))
    monkeypatch.setattr(isvc, "_log_audit", audit)
    other = FakeConn(rows={"NOWAIT": {
        "id": uuid4(), "workflow_status": "field_collected", "entity_code": "TESORO",
        "collection_type": "field", "collected_by": uuid4(),
        "fi_entity_id": None, "fi_location_id": None,
    }})
    await inspection_routes.validate_field_reconciliation(uuid4(), db=other, current_user=supervisor, _=None)
    update = next(args for sql, args in other.executed if "validated_by_agent_id" in sql)
    assert update[0] == profile_id  # agent_profiles.id, never users.id


# ===================================================== public verification

def _verify_db(monkeypatch, payment):
    from app.modules.payments.api import verify_routes

    conn = FakeConn(rows={"WHERE sp.receipt_number": payment})

    class Manager:
        @contextlib.asynccontextmanager
        async def get_connection(self):
            yield conn

    monkeypatch.setattr(verify_routes, "db_manager", Manager())
    return verify_routes


@pytest.mark.asyncio
async def test_receipt_not_found_and_bad_token_are_indistinguishable(monkeypatch):
    vr = _verify_db(monkeypatch, None)
    missing = await vr.verify_receipt("REC-2026-000001", t="0" * 16)
    vr = _verify_db(monkeypatch, {
        "id": uuid4(), "receipt_number": "REC-2026-000002", "payment_reference": "x",
        "total_amount": 10, "currency": "XAF", "payment_method": "cash",
        "paid_at": datetime.now(timezone.utc), "validated_by_agent_id": None,
        "validated_at": None, "service_request_id": None, "user_id": uuid4(),
    })
    monkeypatch.setattr(vr.receipt_service, "verify_receipt_token", lambda **k: False)
    forged = await vr.verify_receipt("REC-2026-000002", t="0" * 16)
    assert missing.valid is False and forged.valid is False
    assert missing.message == forged.message


def test_verify_router_is_rate_limited_and_validator_join_is_by_profile():
    from app.modules.payments.api.verify_routes import router

    assert router.dependencies, "public verification must be rate limited"
    src = _src("modules/payments/api/verify_routes.py")
    assert "WHERE ap.id = $1" in src


def test_certificate_response_has_discriminator_and_token_first():
    from app.modules.payments.api.verify_routes import CertificateVerificationResponse

    assert CertificateVerificationResponse(valid=False, certificate_number="CLC-1", message="m").verification_type == "certificate"
    src = _src("modules/payments/api/verify_routes.py")
    cert = src[src.index("async def verify_certificate("):]
    assert cert.index("verify_certificate_token(") < cert.index('row["status"] != "complete"')


def test_web_verify_page_renders_certificates_without_hardcoded_api():
    page = (PACKAGES / "web/src/app/[locale]/(public)/verify/[receiptNumber]/page.tsx").read_text(encoding="utf-8")
    assert "isCertificateResult(result)" in page
    assert "taxasge-api.emacsah.com" not in page


# ===================================================== licence scope

def _scope(**kw):
    from app.modules.fiscal_services.api.license_routes import AgentScope

    base = dict(city_id=None, fee_type=None, ministry_id=None, processing_mode=None, is_scoped=True)
    base.update(kw)
    return AgentScope(**base)


@pytest.mark.asyncio
async def test_licence_scope_fails_closed(monkeypatch):
    from app.modules.fiscal_services.api import license_routes
    from app.modules.fiscal_services.services.oms_agent_service import OmsAgentService

    async def not_oms(db, uid):
        raise ValueError("role agent_onrc is not an OMS processor")

    monkeypatch.setattr(OmsAgentService, "resolve_agent_context", staticmethod(not_oms))
    agent = SimpleNamespace(id=str(uuid4()), role="agent")
    with pytest.raises(HTTPException) as exc:
        await license_routes.get_agent_scope(db=None, current_user=agent)
    assert exc.value.status_code == 403

    for role in ("business", "citizen", "accountant", "funcionario"):
        with pytest.raises(HTTPException):
            await license_routes.get_agent_scope(db=None, current_user=SimpleNamespace(id="u", role=role))

    admin = await license_routes.get_agent_scope(db=None, current_user=SimpleNamespace(id="u", role="admin"))
    assert admin.is_scoped is False


@pytest.mark.asyncio
async def test_licence_detail_check_matches_list_predicates():
    city = uuid4()
    row = {"id": uuid4(), "city_id": city, "processing_mode": "per_line"}

    with pytest.raises(HTTPException):
        await _scope(city_id=city, processing_mode="consolidated").ensure_license(FakeConn(), row)
    with pytest.raises(HTTPException):
        await _scope(city_id=city, fee_type="chamber").ensure_license(
            FakeConn(vals={"license_obligations": False}), row
        )
    await _scope(city_id=city, fee_type="chamber").ensure_license(
        FakeConn(vals={"license_obligations": True}), row
    )


@pytest.mark.asyncio
async def test_obligation_outside_fee_type_is_refused():
    with pytest.raises(HTTPException):
        await _scope(fee_type="chamber").ensure_obligations(
            FakeConn(vals={"license_obligations": 1}), [uuid4()]
        )
    await _scope(fee_type="chamber").ensure_obligations(FakeConn(vals={"license_obligations": 0}), [uuid4()])


@pytest.mark.asyncio
async def test_explicit_fee_type_cannot_widen_scope(monkeypatch):
    from app.modules.fiscal_services.api import license_routes
    FeeTypeFilter = license_routes.FeeTypeFilter

    async def get_license(db, lid):
        return {"id": lid, "city_id": None, "processing_mode": None}

    monkeypatch.setattr(license_routes.LicenseService, "get_license", staticmethod(get_license))
    scope = _scope(fee_type="chamber")
    db = FakeConn(vals={"license_obligations": True})
    other = next(f for f in FeeTypeFilter if f.value != "chamber")
    with pytest.raises(HTTPException) as exc:
        await license_routes.list_obligations(
            uuid4(), fee_type=other, status=None, page=1, page_size=10, db=db, scope=scope, _=None,
        )
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_batch_renewal_is_admin_only():
    from app.modules.fiscal_services.api import license_routes

    with pytest.raises(HTTPException) as exc:
        await license_routes.renew_batch(
            fiscal_year=2027, db=None, current_user=SimpleNamespace(id="u"), scope=_scope(), _=None,
        )
    assert exc.value.status_code == 403


def test_onrc_licence_grants_revoked_by_migration():
    sql = (MIGRATIONS / "341_revoke_onrc_licence_permissions.sql").read_text(encoding="utf-8")
    assert "agent_onrc" in sql and "supervisor_onrc" in sql
    for perm in ("view_bundles", "process_obligations", "manage_bundles"):
        assert f"fiscal_service.{perm}" in sql
    assert "set_config('app.current_user_id'" in sql


# ===================================================== JWT signing key

def test_jwt_has_no_default_secret(monkeypatch):
    from app.modules.auth.services import jwt_service

    assert "change-in-production" not in inspect.getsource(jwt_service)
    monkeypatch.delenv("JWT_SECRET_KEY", raising=False)
    for env in ("development", "staging", "production"):
        monkeypatch.setenv("ENVIRONMENT", env)
        with pytest.raises(RuntimeError):
            jwt_service.JWTService()
    monkeypatch.setenv("ENVIRONMENT", "testing")
    a, b = jwt_service.JWTService(), jwt_service.JWTService()
    assert a.secret_key != b.secret_key and len(a.secret_key) >= 48
    monkeypatch.setenv("JWT_SECRET_KEY", "s" * 64)
    assert jwt_service.JWTService().secret_key == "s" * 64


# ===================================================== SMS provider

def test_sms_client_built_from_provider_settings_only():
    from app.modules.communications.services.sms_provider_service import SmsService, get_sms_service

    for path in APP.rglob("*.py"):
        assert "y45e8g" not in path.read_text(encoding="utf-8", errors="ignore"), path
    with pytest.raises(ValueError):
        SmsService(provider="infobip", api_key="k")  # no account host
    svc = get_sms_service({"api_key": "k", "api_base_url": "https://acct.api.infobip.com",
                           "config": {"sender_id": "Facil"}})
    assert svc._provider.base_url == "https://acct.api.infobip.com"


@pytest.mark.parametrize("url", [
    "https://attacker.example.com",
    "http://acct.api.infobip.com",
    "https://acct.api.infobip.com.attacker.net",
    "https://user:pw@acct.api.infobip.com",
    "https://acct.api.infobip.com:8443",
    "https://acct.api.infobip.com/redirect?to=x",
    "https://169.254.169.254",
    "",
])
def test_infobip_host_cannot_be_redirected(url):
    from app.modules.communications.services.provider_settings_service import _validate_base_url
    from app.modules.communications.services.sms_provider_service import (
        InfobipSmsProvider, normalize_infobip_base_url,
    )

    with pytest.raises(ValueError):
        normalize_infobip_base_url(url)
    with pytest.raises(ValueError):
        InfobipSmsProvider(api_key="k", base_url=url)
    with pytest.raises(HTTPException) as exc:
        _validate_base_url("INFOBIP_SMS", SimpleNamespace(api_base_url=url))
    assert exc.value.status_code == 422


def test_infobip_account_host_accepted():
    from app.modules.communications.services.sms_provider_service import normalize_infobip_base_url

    assert normalize_infobip_base_url("acct1.api.infobip.com") == "https://acct1.api.infobip.com"
    assert normalize_infobip_base_url("https://ACCT1.api.infobip.com/") == "https://acct1.api.infobip.com"


@pytest.mark.asyncio
async def test_infobip_key_comes_from_secret_manager(monkeypatch):
    import app.core.secrets as secrets_mod
    from app.modules.communications.repositories.provider_settings_repository import (
        ProviderSettingsRepository,
    )

    monkeypatch.setattr(secrets_mod, "get_secret", lambda name: "sm-key" if name == "infobip-api-key" else None)
    db = FakeConn(rows={"FROM communication_provider_settings": {
        "api_key_encrypted": "should-never-be-read", "api_secret_encrypted": None,
        "api_base_url": "https://acct.api.infobip.com", "config": {"sender_id": "Facil"},
    }})
    creds = await ProviderSettingsRepository().get_decrypted_credentials(db, "INFOBIP_SMS")
    assert creds["api_key"] == "sm-key"


def test_admin_cannot_store_secret_managed_key():
    from app.modules.communications.services.provider_settings_service import (
        _reject_secret_managed_key,
    )

    with pytest.raises(HTTPException) as exc:
        _reject_secret_managed_key("INFOBIP_SMS", SimpleNamespace(api_key="k", api_secret=None))
    assert exc.value.status_code == 422
    _reject_secret_managed_key("SENDGRID_EMAIL", SimpleNamespace(api_key="k", api_secret=None))


# ===================================================== crash fixes

def test_no_dict_access_on_user_model_in_fixed_routes():
    for rel in ("modules/agents/api/analyst_routes.py", "modules/admin/api/monitoring_routes.py"):
        src = _src(rel)
        assert "current_user.get(" not in src, rel
        assert "current_user: Dict[str, Any]" not in src, rel


def test_monitoring_rebalance_call_matches_signature():
    src = _src("modules/admin/api/monitoring_routes.py")
    assert 'rebalance_entity_workload(\n                        row["entity_id"], db' in src.replace("\r\n", "\n")
    assert 'r.get("reassignments_made", 0)' in src


def test_rebalance_only_moves_service_requests():
    assert "AND a.item_type = 'service_request'" in _src(
        "modules/assignment/services/workload_rebalance_service.py"
    )


def test_agent_photo_uses_existing_storage_module():
    src = _src("modules/service_requests/api/agent_routes.py")
    assert "documents.services.firebase_storage_service" not in src
    assert "expires_in=600" not in src


# ===================================================== client-side keys

def test_mobile_has_no_hardcoded_storage_keys():
    for path in (PACKAGES / "mobile" / "src").rglob("*.ts*"):
        if "__tests__" in path.parts:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        assert "facil-mmkv-key" not in text and "facil-notif-key" not in text, path
        assert not re.search(r"encryptionKey:\s*['\"]", text), path


def test_web_has_no_dev_project_fallback():
    assert not (PACKAGES / "web/src/lib/firebase.ts").exists()
    assert "taxasge-dev" not in (PACKAGES / "web/src/core/config/app.ts").read_text(encoding="utf-8")
