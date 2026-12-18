"""
Phase 4c-2 — secret separation, cron authentication, LLM tool scope (2026-12-17).

- QR/receipt HMAC: six copies of a fallback chain ending in constants
  published in this repository; inspection QR codes were signed with
  "dev-only-…" everywhere but ENVIRONMENT=production (staging = live).
- TOTP and provider API keys were Fernet keys derived from JWT_SECRET_KEY
  (provider: ``secret[:32]`` or "default-secret-key"); the 2026-12-15 JWT
  rotation silently broke every TOTP secret, and the backup-code path was
  unreachable once decryption failed.
- Cron: non-constant-time comparisons, /auth/cron/auth-cleanup fell back to
  JWT_SECRET_KEY, and /companies/dashboard/cron/refresh-company-stats ran
  with NO authentication when the header was absent.
- Analyst LLM: model-supplied ``_*``/``workflow_codes`` arguments filled any
  scope key absent from the context, and a TypeError re-ran the tool with the
  model's arguments only (no scope → ``_is_main_office`` default = global).
"""

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

APP = Path(__file__).resolve().parents[2] / "app"
REPO = Path(__file__).resolve().parents[4]


def _settings(monkeypatch, **values):
    import app.config as config

    fake = SimpleNamespace(**values)
    monkeypatch.setattr(config, "get_settings", lambda: fake)
    return fake


# ------------------------------------------------------------ receipt HMAC

def test_receipt_secret_required(monkeypatch):
    from app.core.secrets import get_receipt_verification_secret

    _settings(monkeypatch, RECEIPT_VERIFICATION_SECRET="")
    with pytest.raises(RuntimeError):
        get_receipt_verification_secret()
    _settings(monkeypatch, RECEIPT_VERIFICATION_SECRET="short")
    with pytest.raises(RuntimeError):
        get_receipt_verification_secret()
    _settings(monkeypatch, RECEIPT_VERIFICATION_SECRET="k" * 64)
    assert get_receipt_verification_secret() == "k" * 64


@pytest.mark.parametrize(
    "module",
    [
        "app.modules.fiscal_services.services.license_pdf_service",
        "app.modules.payments.api.verify_routes",
        # Inspection documents and exports sign through the registry (phase C).
        "app.modules.shared.services.document_registry",
        "app.modules.payments.services.payment_slip_service",
    ],
)
def test_every_qr_signer_uses_the_mandatory_key(monkeypatch, module):
    import importlib

    mod = importlib.import_module(module)
    _settings(monkeypatch, RECEIPT_VERIFICATION_SECRET="", ENVIRONMENT="staging", JWT_SECRET_KEY="j" * 64)
    with pytest.raises(RuntimeError):
        mod._get_verification_secret()


def test_no_published_or_derived_secret_left_in_app():
    banned = (
        "taxasge-verify-fallback-key",
        "dev-only-inspection-verify",
        "hmac-fallback",
        "default-secret-key",
    )
    offenders = []
    for path in APP.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore")
        for b in banned:
            if b in text:
                offenders.append(f"{path.relative_to(APP)}: {b}")
        # JWT_SECRET_KEY may only be read where JWTs are signed/configured.
        rel = str(path.relative_to(APP)).replace("\\", "/")
        if "JWT_SECRET_KEY" in text and rel not in {
            "config.py", "core/secrets.py", "modules/auth/services/jwt_service.py",
        }:
            offenders.append(f"{rel}: JWT_SECRET_KEY reuse")
    assert offenders == []


# ------------------------------------------------------------ Fernet keys

def test_fernet_key_required(monkeypatch):
    from app.core.secrets import get_fernet_key

    _settings(monkeypatch, TOTP_ENCRYPTION_KEY="")
    with pytest.raises(RuntimeError):
        get_fernet_key("TOTP_ENCRYPTION_KEY")


def test_totp_fernet_never_derived_from_jwt(monkeypatch):
    from app.modules.auth.services import two_factor_service as mod

    _settings(monkeypatch, TOTP_ENCRYPTION_KEY="", JWT_SECRET_KEY="j" * 64)
    with pytest.raises(RuntimeError):
        mod._get_fernet()


def test_provider_encryption_fails_closed_and_roundtrips(monkeypatch):
    from app.modules.communications.repositories.provider_settings_repository import (
        ProviderSettingsRepository,
    )

    repo = ProviderSettingsRepository()  # construction never needs the key
    _settings(monkeypatch, PROVIDER_ENCRYPTION_KEY="")
    with pytest.raises(RuntimeError):
        repo._encrypt("api-key")
    _settings(monkeypatch, PROVIDER_ENCRYPTION_KEY=Fernet.generate_key().decode())
    token = repo._encrypt("api-key")
    assert token != "api-key" and repo._decrypt(token) == "api-key"


class _UserRepo:
    def __init__(self, backup_hashes):
        self.data = {
            "two_factor_enabled": True,
            "two_factor_secret": "gAAAAA-undecryptable",
            "two_factor_backup_codes": backup_hashes,
        }
        self.updated = None

    async def get_by_id(self, user_id):
        return self.data

    async def update_backup_codes(self, user_id, remaining):
        self.updated = remaining
        return True


@pytest.mark.asyncio
async def test_backup_code_still_works_when_totp_secret_is_undecryptable(monkeypatch):
    from app.modules.auth.services.two_factor_service import TwoFactorService

    _settings(monkeypatch, TOTP_ENCRYPTION_KEY=Fernet.generate_key().decode())
    svc = TwoFactorService.__new__(TwoFactorService)
    svc.issuer_name = "TaxasGE"
    code = "ABCD-EFGH"
    svc.user_repo = _UserRepo([svc.hash_backup_code(code)])
    assert await svc.verify_login_code("u1", code) is True
    assert svc.user_repo.updated == []


@pytest.mark.asyncio
async def test_undecryptable_secret_and_wrong_code_is_unavailable_not_success(monkeypatch):
    from app.modules.auth.services.two_factor_service import TwoFactorService

    _settings(monkeypatch, TOTP_ENCRYPTION_KEY=Fernet.generate_key().decode())
    svc = TwoFactorService.__new__(TwoFactorService)
    svc.issuer_name = "TaxasGE"
    svc.user_repo = _UserRepo([svc.hash_backup_code("ABCD-EFGH")])
    with pytest.raises(Exception, match="temporarily unavailable"):
        await svc.verify_login_code("u1", "123456")


# -------------------------------------------------------------------- cron

def test_cron_auth_constant_time(monkeypatch):
    import app.core.cron_auth as cron
    import app.core.secrets as secrets_mod

    monkeypatch.setattr(secrets_mod, "get_cron_secret", lambda: "c" * 40)
    _settings(monkeypatch, CRON_SECRET=None)
    assert "hmac.compare_digest" in inspect.getsource(cron.verify_cron_auth)
    assert cron.verify_cron_auth("c" * 40) is True
    for bad in (None, "", "c" * 39, "x" * 40):
        with pytest.raises(HTTPException):
            cron.verify_cron_auth(bad)


def test_auth_cleanup_has_no_jwt_fallback():
    src = (APP / "modules/auth/api/auth_routes.py").read_text(encoding="utf-8")
    i = src.index("async def cron_auth_cleanup(")
    body = src[i:i + 2500]
    assert "verify_cron_auth(" in body
    assert "JWT_SECRET_KEY" not in body


def test_company_stats_refresh_requires_cron_secret(monkeypatch):
    import app.core.secrets as secrets_mod
    from app.database.connection import get_database
    from app.modules.companies.api.company_dashboard_routes import router

    monkeypatch.setattr(secrets_mod, "get_cron_secret", lambda: "c" * 40)
    _settings(monkeypatch, CRON_SECRET=None)

    class _DB:
        async def fetchval(self, *a):
            return False

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_database] = lambda: _DB()
    client = TestClient(app)
    assert client.post("/dashboard/cron/refresh-company-stats").status_code == 403
    assert client.post("/dashboard/cron/refresh-company-stats",
                       headers={"X-Cron-Secret": "wrong"}).status_code == 403
    ok = client.post("/dashboard/cron/refresh-company-stats", headers={"X-Cron-Secret": "c" * 40})
    assert ok.status_code == 200


def test_deploy_injects_dedicated_keys():
    wf = (REPO / ".github/workflows/deploy-backend-staging.yml").read_text(encoding="utf-8")
    assert '--set-secrets="TOTP_ENCRYPTION_KEY=totp-encryption-key:latest"' in wf
    assert '--set-secrets="PROVIDER_ENCRYPTION_KEY=provider-encryption-key:latest"' in wf


# ------------------------------------------------------- LLM tool scope

def test_model_cannot_set_scope_kwargs():
    from app.modules.shared.services.base_analyst_service import strip_scope_kwargs

    out = strip_scope_kwargs({
        "date_from": "2026-01-01", "_entity_code": "TESORO", "_is_main_office": True,
        "_user_id": "x", "workflow_codes": ["ALL"],
    })
    assert out == {"date_from": "2026-01-01"}


def test_accepted_kwargs_keeps_scope_and_drops_unknown():
    from app.modules.shared.services.base_analyst_service import accepted_kwargs

    async def tool(conn, date_from=None, _entity_code=None, _is_main_office=True):
        return None

    async def flexible(conn, **kwargs):
        return None

    merged = {"date_from": "d", "_entity_code": "DGT", "_is_main_office": False, "extra": 1}
    assert accepted_kwargs(tool, merged) == {"date_from": "d", "_entity_code": "DGT", "_is_main_office": False}
    assert accepted_kwargs(flexible, merged) == merged


def test_no_unscoped_type_error_fallback():
    src = (APP / "modules/shared/services/base_analyst_service.py").read_text(encoding="utf-8")
    assert "fall back to fn_args only" not in src
    assert "strip_scope_kwargs(fn_args)" in src
    assert "accepted_kwargs(fn, merged_args)" in src
