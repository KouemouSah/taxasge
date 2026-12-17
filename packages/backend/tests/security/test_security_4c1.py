"""
Phase 4c-1 — fail-closed authorization defects (2026-12-17).

Each block pins one defect closed:
- ``require_permissions`` returned the guard's ``None`` as ``current_user``
  (every /funcionario/verificacion agent route answered 500) and its
  multi-permission branch returned a decorator, not a dependency;
- permission names checked in code but absent from the DB (only ``admin``
  passed): renamed to the existing names or created by migration 339;
- asyncpg ``UUID`` compared to ``str`` ids: every owner refused
  (payments, declarations, documents, user management);
- PUT /payments/{id}: fixing the owner comparison alone would have let a
  citizen mark their own payment completed — now ``payment.update`` only;
- declarations: an owner editing a draft could set status/processor notes;
- payment idempotency key replay returned another user's payment;
- chatbot: a foreign conversation_id was loaded into the LLM context and
  appended to;
- auth_routes' own get_current_user ignored suspension;
  get_current_user_optional ignored password_must_change;
- verified identifiers: a malformed request id raised 500.
"""

import inspect
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.core.ids import same_id

APP = Path(__file__).resolve().parents[2] / "app"
MIGRATIONS = Path(__file__).resolve().parents[2] / "database" / "migrations"


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


# ---------------------------------------------------------------- same_id

@pytest.mark.parametrize(
    "a,b,expected",
    [
        (UUID("6f1c0d5e-1111-4222-8333-944455556666"), "6f1c0d5e-1111-4222-8333-944455556666", True),
        ("6F1C0D5E-1111-4222-8333-944455556666", UUID("6f1c0d5e-1111-4222-8333-944455556666"), True),
        (UUID("6f1c0d5e-1111-4222-8333-944455556666"), "6f1c0d5e-1111-4222-8333-944455556667", False),
        (None, None, False),
        (None, "x", False),
        ("", "", False),
    ],
)
def test_same_id_matrix(a, b, expected):
    assert same_id(a, b) is expected


# ------------------------------------------------------ require_permissions

def _app_with(require_permissions, granted: bool):
    from app.modules.auth.dependencies import get_current_user
    from app.modules.permissions.services.permission_service import get_permission_service

    user = SimpleNamespace(id=str(uuid4()))

    class _Perms:
        async def has_permission(self, user_id, name, user=None):
            return granted

    app = FastAPI()

    @app.get("/x")
    async def route(current_user=Depends(require_permissions(["funcionario_verificacion.process"]))):
        return {"id": current_user.id}

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_permission_service] = lambda: _Perms()
    return TestClient(app), user


def test_require_permissions_returns_the_user_when_granted():
    from app.modules.auth.dependencies import require_permissions

    client, user = _app_with(require_permissions, granted=True)
    resp = client.get("/x")
    assert resp.status_code == 200
    assert resp.json() == {"id": user.id}


def test_require_permissions_403_when_denied():
    from app.modules.auth.dependencies import require_permissions

    client, _ = _app_with(require_permissions, granted=False)
    assert client.get("/x").status_code == 403


def test_require_permissions_multi_is_a_dependency_not_a_decorator():
    from app.modules.auth.dependencies import require_permissions

    dep = require_permissions(["a.b", "c.d"])
    params = inspect.signature(dep).parameters
    assert set(params) == {"_guard", "current_user"}


# ------------------------------------------------------- permission names

def test_verificacion_uses_existing_permission_names():
    src = _src("modules/funcionario/api/verificacion_routes.py")
    assert "funcionario.verificacion." not in src
    assert src.count('require_permissions(["funcionario_verificacion.') == 4


def test_user_management_uses_existing_permission_names():
    src = _src("modules/admin/api/user_management_routes.py")
    for bad in ('"users.view"', '"users.update_any"', '"users.view_any_activities"'):
        assert bad not in src
    assert src.count("if current_user.id != user_id") == 0


def test_migration_339_creates_route_permissions_with_audit_actor():
    sql = (MIGRATIONS / "339_missing_route_permissions.sql").read_text(encoding="utf-8")
    for name in ("company.unarchive", "company.hard_delete", "company.manage", "admin.view_security"):
        assert f"'{name}'" in sql
    # Without an explicit actor the audit trigger's nil-UUID default breaks the FK
    # and the whole migration fails (what silently happened to migration 314).
    assert "set_config('app.current_user_id'" in sql
    assert "RAISE EXCEPTION" in sql
    for route_file, name in [
        ("modules/companies/api/company_routes.py", "company.unarchive"),
        ("modules/companies/api/company_routes.py", "company.hard_delete"),
        ("modules/companies/api/company_routes.py", "company.manage"),
        ("modules/permissions/api/permission_routes.py", "admin.view_security"),
    ]:
        assert f'"{name}"' in _src(route_file)


# ---------------------------------------------------------------- payments

class _PermService:
    def __init__(self, granted):
        self.granted = set(granted)
        self.asked = []

    async def has_permission(self, user_id, name, user=None):
        self.asked.append(name)
        return name in self.granted


@pytest.fixture
def payment_routes(monkeypatch):
    from app.modules.payments.api import payment_routes as mod
    return mod


def _patch_perms(monkeypatch, mod, granted=()):
    svc = _PermService(granted)
    monkeypatch.setattr(mod, "create_permission_service", lambda db: svc)
    return svc


@pytest.mark.asyncio
async def test_owner_reads_own_payment_despite_uuid_type(monkeypatch, payment_routes):
    owner = uuid4()
    row = {"user_id": owner}

    async def get_by_id(db, pid):
        return row

    monkeypatch.setattr(payment_routes.repository, "get_by_id", get_by_id)
    monkeypatch.setattr(payment_routes, "PaymentResponse", lambda **kw: kw)
    result = await payment_routes.get_payment("p1", SimpleNamespace(id=str(owner)), db=None)
    assert result["user_id"] == owner


@pytest.mark.asyncio
async def test_other_user_cannot_read_payment(monkeypatch, payment_routes):
    async def get_by_id(db, pid):
        return {"user_id": uuid4()}

    monkeypatch.setattr(payment_routes.repository, "get_by_id", get_by_id)
    with pytest.raises(HTTPException) as exc:
        await payment_routes.get_payment("p1", SimpleNamespace(id=str(uuid4())), db=None)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_owner_cannot_update_payment_state(monkeypatch, payment_routes):
    owner = uuid4()
    fetched = []

    async def get_by_id(db, pid):
        fetched.append(pid)
        return {"user_id": owner}

    monkeypatch.setattr(payment_routes.repository, "get_by_id", get_by_id)
    svc = _patch_perms(monkeypatch, payment_routes, granted=())
    with pytest.raises(HTTPException) as exc:
        await payment_routes.update_payment("p1", SimpleNamespace(), SimpleNamespace(id=str(owner)), db=None)
    assert exc.value.status_code == 403
    assert svc.asked == ["payment.update"]
    assert fetched == []  # denied before any read


@pytest.mark.asyncio
async def test_back_office_updates_payment(monkeypatch, payment_routes):
    async def get_by_id(db, pid):
        return {"user_id": uuid4()}

    async def update(db, pid, data):
        return {"id": pid}

    monkeypatch.setattr(payment_routes.repository, "get_by_id", get_by_id)
    monkeypatch.setattr(payment_routes.repository, "update", update)
    monkeypatch.setattr(payment_routes, "PaymentResponse", lambda **kw: kw)
    _patch_perms(monkeypatch, payment_routes, granted=("payment.update",))
    result = await payment_routes.update_payment("p1", SimpleNamespace(), SimpleNamespace(id=str(uuid4())), db=None)
    assert result == {"id": "p1"}


@pytest.mark.asyncio
async def test_foreign_idempotency_key_is_a_conflict(monkeypatch, payment_routes):
    me = str(uuid4())

    async def by_key(db, key):
        return {"user_id": uuid4(), "id": "victim-payment"}

    monkeypatch.setattr(payment_routes.repository, "get_by_idempotency_key", by_key)
    payment = SimpleNamespace(user_id=me, idempotency_key="k1")
    with pytest.raises(HTTPException) as exc:
        await payment_routes.create_payment(payment, SimpleNamespace(id=me), db=None)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_own_idempotency_key_returns_existing(monkeypatch, payment_routes):
    me = uuid4()

    async def by_key(db, key):
        return {"user_id": me, "id": "mine"}

    monkeypatch.setattr(payment_routes.repository, "get_by_idempotency_key", by_key)
    monkeypatch.setattr(payment_routes, "PaymentResponse", lambda **kw: kw)
    payment = SimpleNamespace(user_id=str(me), idempotency_key="k1")
    result = await payment_routes.create_payment(payment, SimpleNamespace(id=str(me)), db=None)
    assert result["id"] == "mine"


# ------------------------------------------------------------- declarations

@pytest.mark.asyncio
async def test_owner_draft_update_cannot_touch_workflow_fields(monkeypatch):
    from app.modules.declarations.api import declaration_routes as mod
    from app.modules.declarations.models import DeclarationUpdate

    owner = uuid4()
    captured = {}

    async def get_by_id(db, did):
        return {"user_id": owner, "status": "draft"}

    async def update(db, did, data):
        captured["data"] = data
        return {"id": did}

    monkeypatch.setattr(mod.declaration_repository, "get_by_id", get_by_id)
    monkeypatch.setattr(mod.declaration_repository, "update", update)
    monkeypatch.setattr(mod, "DeclarationResponse", lambda **kw: kw)
    _patch_perms(monkeypatch, mod, granted=())

    body = DeclarationUpdate(status="submitted", processor_notes="ok", rejection_reason="x", taxpayer_notes="mine")
    await mod.update_declaration("d1", body, credentials=None, current_user=SimpleNamespace(id=str(owner)), db=None)
    sent = captured["data"].dict(exclude_unset=True)
    assert sent == {"taxpayer_notes": "mine"}


@pytest.mark.asyncio
async def test_stranger_cannot_update_declaration(monkeypatch):
    from app.modules.declarations.api import declaration_routes as mod
    from app.modules.declarations.models import DeclarationUpdate

    async def get_by_id(db, did):
        return {"user_id": uuid4(), "status": "draft"}

    monkeypatch.setattr(mod.declaration_repository, "get_by_id", get_by_id)
    _patch_perms(monkeypatch, mod, granted=())
    with pytest.raises(HTTPException) as exc:
        await mod.update_declaration("d1", DeclarationUpdate(), credentials=None,
                                     current_user=SimpleNamespace(id=str(uuid4())), db=None)
    assert exc.value.status_code == 403


def test_no_raw_uuid_str_ownership_comparisons_left():
    for rel in ("modules/declarations/api/declaration_routes.py",
                "modules/payments/api/payment_routes.py",
                "modules/documents/api/document_routes.py"):
        src = _src(rel)
        assert '["user_id"] != user_id' not in src, rel
        assert "document.user_id != current_user.id" not in src, rel


# ----------------------------------------------------------------- chatbot

class _ConvDB:
    def __init__(self, row):
        self.row = row

    async def fetchrow(self, query, *args):
        return self.row


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner,caller,owned",
    [
        ("same", "same", True),
        ("other", "same", False),
        (None, "same", False),     # anonymous thread, authenticated caller
        ("other", None, False),    # user thread, anonymous caller
        (None, None, True),
    ],
)
async def test_load_conversation_ownership(owner, caller, owned):
    from app.modules.chatbot.services.chatbot_service_rag import ChatbotServiceRAG

    me = uuid4()
    ids = {"same": me, "other": uuid4(), None: None}
    db = _ConvDB({"messages": '[{"role":"user","content":"hi"}]', "user_id": ids[owner]})
    caller_id = str(me) if caller == "same" else None
    got_owned, messages = await ChatbotServiceRAG._load_conversation(None, db, "c1", caller_id)
    assert got_owned is owned
    assert (messages is not None) is owned


@pytest.mark.asyncio
async def test_missing_conversation_is_owned_and_empty():
    from app.modules.chatbot.services.chatbot_service_rag import ChatbotServiceRAG

    assert await ChatbotServiceRAG._load_conversation(None, _ConvDB(None), "c1", "u") == (True, None)


def test_conversation_upsert_never_appends_to_foreign_thread():
    src = _src("modules/chatbot/services/chatbot_service_rag.py")
    assert "WHERE chatbot_conversations.user_id IS NOT DISTINCT FROM EXCLUDED.user_id" in src
    assert "conversation_id = str(uuid.uuid4())" in src


# -------------------------------------------------------------------- auth

def _auth_routes_with(monkeypatch, status_value):
    from app.modules.auth.api import auth_routes as mod
    import app.repositories.user_repository as repo_mod

    class _Auth:
        async def validate_access_token(self, token):
            return {"sub": "u1", "type": "access"}

    class _Repo:
        async def get_by_id(self, uid):
            return {"id": uid, "status": status_value}

    monkeypatch.setattr(mod, "get_auth_service", lambda: _Auth())
    monkeypatch.setattr(repo_mod, "get_user_repository", lambda: _Repo())
    return mod


@pytest.mark.asyncio
@pytest.mark.parametrize("status_value", ["suspended", "deactivated", "inactive"])
async def test_auth_routes_dependency_refuses_blocked_accounts(monkeypatch, status_value):
    mod = _auth_routes_with(monkeypatch, status_value)
    with pytest.raises(HTTPException) as exc:
        await mod.get_current_user(SimpleNamespace(credentials="t"))
    assert exc.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("status_value", ["active", "pending_verification"])
async def test_auth_routes_dependency_keeps_resend_and_change_flows(monkeypatch, status_value):
    mod = _auth_routes_with(monkeypatch, status_value)
    assert (await mod.get_current_user(SimpleNamespace(credentials="t")))["sub"] == "u1"


@pytest.mark.asyncio
@pytest.mark.parametrize("must_change,expected_anonymous", [(True, True), (False, False)])
async def test_optional_auth_treats_flagged_account_as_anonymous(monkeypatch, must_change, expected_anonymous):
    from app.modules.auth.middleware import auth_middleware as mod

    user = SimpleNamespace(id="u1", status="active", password_must_change=must_change)

    class _Auth:
        async def validate_access_token(self, token):
            return {"sub": "u1"}

    class _Repo:
        async def find_by_id(self, uid):
            return user

    monkeypatch.setattr(mod, "get_auth_service", lambda: _Auth())
    monkeypatch.setattr(mod, "get_user_repository", lambda: _Repo())
    result = await mod.get_current_user_optional(SimpleNamespace(credentials="t"))
    assert (result is None) is expected_anonymous


# ------------------------------------------------------ verified identifiers

@pytest.mark.parametrize("fn", ["get_verification_details", "verify_identifier"])
def test_verified_identifier_routes_type_request_id(fn):
    from app.modules.verified_identifiers.api import verified_identifiers_routes as mod

    assert inspect.signature(getattr(mod, fn)).parameters["request_id"].annotation is UUID
