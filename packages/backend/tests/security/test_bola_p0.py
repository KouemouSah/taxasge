"""
Phase 4a (2026-12-17) — P0 broken-access-control fixes, pinned.

- No unauthenticated e-mail relay: /communications/email/{verification,password-reset,2fa} are gone,
  and every communications route that takes a user requires a communication.* permission.
- send-with-template refuses the security templates (codes / reset links) even for admins.
- Agent profile routes need agent.* permissions (citizens could list agents and reactivate one).
- Batch submit: a personal declaration (no company) is only submitted by its owner.
- Login lockout counts per account in one atomic UPDATE — no reset when the IP changes.
- Admin WebSocket gate uses database values, never the JWT role claim.
"""

import ast
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

BACKEND = Path(__file__).resolve().parents[2]
COMM_API = BACKEND / "app/modules/communications/api"
ROUTE_DECORATORS = {"get", "post", "put", "patch", "delete"}


def _routes(path: Path):
    """(function name, http method, route path, permissions required) for every route in a file."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                    and dec.func.attr in ROUTE_DECORATORS and dec.args
                    and isinstance(dec.args[0], ast.Constant)):
                perms = {
                    sub.args[0].value for sub in ast.walk(node.args)
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name)
                    and sub.func.id == "permission_required" and sub.args
                }
                yield node.name, dec.func.attr, dec.args[0].value, perms, ast.unparse(node.args)


# ---------------------------------------------------------------- communications
REMOVED_PUBLIC_RELAYS = ("/api/v1/communications/email/verification",
                         "/api/v1/communications/email/password-reset",
                         "/api/v1/communications/email/2fa")

# Routes deliberately left without a permission (no user data, no side effect).
COMM_PUBLIC_OK = {("communication_routes.py", "list_email_templates"),
                  ("sms_templates_routes.py", "health_check"),
                  ("ussd_routes.py", "list_operators")}


def test_public_email_relays_are_gone():
    from app.main import app
    from starlette.routing import Match

    for path in REMOVED_PUBLIC_RELAYS:
        scope = {"type": "http", "path": path, "method": "POST", "root_path": ""}
        assert not any(r.matches(scope)[0] == Match.FULL for r in app.router.routes), path


@pytest.mark.parametrize("filename", ["communication_routes.py", "notification_templates_routes.py",
                                      "push_templates_routes.py", "sms_templates_routes.py",
                                      "ussd_routes.py", "email_templates_routes.py",
                                      "provider_settings_routes.py"])
def test_every_communications_route_requires_a_communication_permission(filename):
    offenders = []
    for name, method, route, perms, _sig in _routes(COMM_API / filename):
        if (filename, name) in COMM_PUBLIC_OK:
            continue
        if not perms & {"communication.view", "communication.manage"}:
            offenders.append(f"{method.upper()} {route} ({name})")
    assert not offenders, f"{filename}: routes without communication.* permission: {offenders}"


@pytest.mark.parametrize("filename", ["notification_templates_routes.py", "push_templates_routes.py",
                                      "sms_templates_routes.py", "ussd_routes.py"])
def test_template_writes_require_manage(filename):
    read_only_posts = {"preview_notification", "preview_push_template", "render_sms_template",
                       "calculate_character_count", "validate_menu_structure"}
    for name, method, route, perms, _sig in _routes(COMM_API / filename):
        if method in {"post", "put", "patch", "delete"} and name not in read_only_posts:
            assert "communication.manage" in perms, f"{method.upper()} {route} ({name})"


@pytest.mark.parametrize("code", ["verification_email", "password_reset", "2fa_code",
                                  "account_lockout", "admin_invitation"])
@pytest.mark.asyncio
async def test_send_with_template_refuses_security_templates(code):
    from app.modules.communications.api.communication_routes import (
        SendWithTemplateRequest, send_email_with_template,
    )

    req = SendWithTemplateRequest(template_code=code, to_email="victim@example.org",
                                  variables={"verification_code": "123456"})
    with pytest.raises(HTTPException) as exc:
        await send_email_with_template(request=req, db=None, current_user=None, _perm=None)
    assert exc.value.status_code == 400


# ---------------------------------------------------------------- agent profiles
AGENT_PROFILE_PERMS = {
    "list_profiles": "agent.view",
    "get_profile": "agent.view",
    "get_profile_neighbors": "agent.view",
    "get_profile_by_user": "agent.view",
    "list_supervisors": "agent.view",
    "list_available_by_ministry": "agent.view",
    "list_available_by_entity": "agent.view",
    "reactivate_profile": "agent.deactivate",
    "get_profile_workload": "agent.view_workload",
    "get_profile_performance": "agent.view_performance",
}


def test_agent_profile_routes_require_agent_permissions():
    found = {name: perms for name, _m, _r, perms, _s in
             _routes(BACKEND / "app/modules/agents/api/profile_routes.py")}
    for name, perm in AGENT_PROFILE_PERMS.items():
        assert perm in found[name], f"{name} must require {perm}, has {found[name]}"


def test_every_agent_profile_route_with_an_id_is_gated():
    """No /profiles/{...} route may rely on authentication alone."""
    offenders = [f"{m.upper()} {r}" for name, m, r, perms, sig in
                 _routes(BACKEND / "app/modules/agents/api/profile_routes.py")
                 if r.startswith("/profiles/") and "{" in r and "get_current_user" in sig and not perms]
    assert not offenders, offenders


# ---------------------------------------------------------------- batch submit
OWNER = str(uuid.uuid4())
OTHER = str(uuid.uuid4())


class _Row(dict):
    """asyncpg.Record stand-in: indexable, dict()-able, ids as uuid.UUID like the driver."""


def _declaration(owner: str, company_id=None, status="submitted"):
    return _Row(id=uuid.uuid4(), user_id=uuid.UUID(owner),
                company_id=uuid.UUID(company_id) if company_id else None,
                declaration_number="D-1", status=status, company_name=None)


async def _submit(declaration, caller):
    from app.modules.declarations.models.batch_operations import BatchSubmitRequest
    from app.modules.declarations.services.batch_service import BatchOperationsService

    conn = AsyncMock()
    conn.fetch = AsyncMock(return_value=[declaration])
    svc = BatchOperationsService(repository=AsyncMock())
    req = BatchSubmitRequest(declaration_ids=[str(declaration["id"])], skip_invalid=True,
                             validate_before_submit=False)
    resp = await svc.batch_submit_declarations(conn, req, caller)
    return resp.results[0]


@pytest.mark.asyncio
async def test_batch_submit_refuses_someone_elses_personal_declaration():
    result = await _submit(_declaration(OWNER), caller=OTHER)
    assert result.status.value == "failed"
    assert result.error == "Declaration not found"  # no existence oracle


@pytest.mark.asyncio
async def test_batch_submit_finds_the_owners_declaration():
    # Former bug: UUID keys vs str ids — every declaration came back "not found".
    # A non-draft declaration owned by the caller now reaches the status check.
    result = await _submit(_declaration(OWNER, status="submitted"), caller=OWNER)
    assert result.status.value == "skipped"
    assert "DRAFT" in (result.error or "")


# ---------------------------------------------------------------- login lockout
@pytest.mark.asyncio
async def test_failed_login_counter_is_one_atomic_update_without_ip_reset():
    from app.modules.users.repositories.user_repository import UserRepository

    repo = UserRepository.__new__(UserRepository)
    repo.db_manager = AsyncMock()
    repo.db_manager.execute_single = AsyncMock(
        return_value={"failed_login_attempts": 5, "locked_until": "2026-12-17T10:00:00Z"})

    out = await repo.increment_failed_login(OWNER, "203.0.113.7")

    repo.db_manager.execute_single.assert_awaited_once()
    sql = repo.db_manager.execute_single.await_args.args[0]
    # One statement: the row is locked (FOR UPDATE) and updated in place.
    assert "FOR UPDATE" in sql and "UPDATE users" in sql
    assert "prev.attempts + 1" in sql
    assert "last_failed_ip !=" not in sql and "last_ip" not in sql
    assert out == {"failed_attempts": 5, "locked_until": "2026-12-17T10:00:00Z", "was_locked": True}


def test_lockout_source_has_no_ip_based_reset():
    src = (BACKEND / "app/modules/users/repositories/user_repository.py").read_text(encoding="utf-8")
    body = src[src.index("async def increment_failed_login"):src.index("async def reset_failed_login")]
    assert "new_attempts = 1" not in body
    assert "SELECT failed_login_attempts" not in body  # no read-then-write race


# ---------------------------------------------------------------- admin websocket
@pytest.mark.parametrize("role,status,must_change,code,allowed", [
    ("admin", "active", False, "admin", True),
    ("agent", "active", False, "supervisor_tesoro", True),
    ("agent", "active", False, "agent_tesoro", False),
    ("citizen", "active", False, None, False),
    ("admin", "suspended", False, "admin", False),      # demoted/suspended admin keeps a JWT
    ("admin", "active", True, "admin", False),          # must change password first
    ("agent", "deactivated", False, "supervisor_dgt", False),
])
def test_ws_admin_gate(role, status, must_change, code, allowed):
    from app.core.ws_routes import is_ws_admin_allowed

    assert is_ws_admin_allowed(role, status, must_change, code) is allowed


def test_ws_no_longer_accepts_query_string_tokens():
    src = (BACKEND / "app/core/ws_routes.py").read_text(encoding="utf-8")
    assert "Query(" not in src
    assert 'claims.get("role"' not in src and "user.get(\"role\"" not in src
