"""Mandatory password change after the 2026-12-14 incident (migration 338).

Guarantees under test:
- a correct login on a flagged account yields a restricted token, never a session;
- the restricted token is refused as an access token and cannot be replayed;
- only a code issued *for a password change* is accepted, and only once;
- every password change rejects weak / re-used passwords, lifts the flag and
  revokes all sessions, including live access tokens (Redis revocation keys);
- flagged users are refused by the auth middleware and by /auth/refresh;
- 2FA secret material is never serialized in API responses;
- password_service coroutines are always awaited (a missing await made the
  old-password check of /users/profile/change-password always pass).
"""
import ast
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from app.modules.auth.repositories.pending_registration_repository import PendingRegistrationRepository
from app.modules.auth.repositories.session_repository import SessionRepository
from app.modules.auth.services import auth_service as auth_mod
from app.modules.auth.services.auth_service import (
    AuthService,
    PasswordChangeCodeError,
    PasswordChangeTokenError,
)
from app.modules.auth.services.jwt_service import get_jwt_service
from app.modules.auth.services.password_change_service import (
    PasswordChangeService,
    PasswordPolicyError,
)
from app.modules.users.models.user import UserResponse
from app.modules.users.repositories.user_repository import UserRepository

BACKEND = Path(__file__).resolve().parents[2]
USER_ID = str(uuid.uuid4())
STRONG = "Nuevo#Clave-2099x"


def _row(**over):
    now = datetime.now(timezone.utc)
    row = {
        "id": USER_ID, "email": "ana@example.com", "role": "citizen", "status": "active",
        "first_name": "Ana", "last_name": "Nguema", "created_at": now, "updated_at": now,
        "password_hash": "$2b$12$hash", "two_factor_enabled": False,
        "password_must_change": True, "role_id": None,
        "two_factor_secret": "JBSWY3DPEHPK3PXP", "two_factor_backup_codes": '["h1","h2"]',
    }
    row.update(over)
    return row


def _service(row):
    """AuthService with real JWT + mapping, mocked I/O."""
    svc = AuthService.__new__(AuthService)
    real_repo = UserRepository()
    svc.user_repo = MagicMock()
    svc.user_repo._map_to_model = real_repo._map_to_model
    svc.user_repo.find_by_email_with_password = AsyncMock(return_value=row)
    svc.user_repo.get_by_id = AsyncMock(return_value=row)
    svc.user_repo.check_account_lockout = AsyncMock(return_value=None)
    svc.user_repo.reset_failed_login = AsyncMock()
    svc.user_repo.update_last_login = AsyncMock()
    svc.session_repo = MagicMock()
    svc.token_repo = MagicMock()
    svc.password_service = MagicMock()
    svc.password_service.verify_password = AsyncMock(return_value=True)
    svc.jwt_service = get_jwt_service()
    svc._create_session = AsyncMock()
    svc._audit_auth_event = AsyncMock()
    return svc


# --------------------------------------------------------------------- login
@pytest.mark.asyncio
async def test_flagged_login_returns_restricted_token_without_session():
    svc = _service(_row())
    result = await svc.login(email="ana@example.com", password="whatever")

    assert result["password_change_required"] is True
    assert "access_token" not in result and "refresh_token" not in result
    assert result["email"] == "an***@example.com"
    svc._create_session.assert_not_awaited()
    svc.user_repo.reset_failed_login.assert_awaited_once()

    claims = svc.jwt_service.decode_token(result["change_token"])
    assert claims["type"] == "pwd_change" and claims["sub"] == USER_ID


@pytest.mark.asyncio
async def test_change_token_is_not_an_access_token():
    svc = _service(_row())
    token = (await svc.login(email="ana@example.com", password="x"))["change_token"]
    assert svc.jwt_service.verify_access_token(token) is None


@pytest.mark.asyncio
async def test_wrong_password_on_flagged_account_reveals_nothing():
    svc = _service(_row())
    svc.password_service.verify_password = AsyncMock(return_value=False)
    svc.user_repo.increment_failed_login = AsyncMock(return_value={"was_locked": False})
    with pytest.raises(Exception, match="Invalid email or password"):
        await svc.login(email="ana@example.com", password="bad")


@pytest.mark.asyncio
async def test_2fa_user_gets_second_factor_before_change_prompt():
    svc = _service(_row(two_factor_enabled=True))
    result = await svc.login(email="ana@example.com", password="x")
    assert result.get("requires_2fa") is True
    assert "change_token" not in result


# ------------------------------------------------------------ change token
@pytest.mark.asyncio
async def test_change_token_cannot_be_replayed_after_change():
    svc = _service(_row())
    token = (await svc.login(email="ana@example.com", password="x"))["change_token"]
    svc.user_repo.get_by_id = AsyncMock(return_value=_row(password_must_change=False))
    with pytest.raises(PasswordChangeTokenError):
        await svc.request_forced_password_change(token)


@pytest.mark.asyncio
async def test_access_or_garbage_token_rejected_as_change_token():
    svc = _service(_row())
    access = svc.jwt_service.create_access_token(subject=USER_ID, user_data={"email": "a", "role": "citizen"})
    for token in (access, "not-a-jwt"):
        with pytest.raises(PasswordChangeTokenError):
            await svc.request_forced_password_change(token)


@pytest.mark.asyncio
async def test_suspended_account_cannot_use_change_token():
    svc = _service(_row())
    token = (await svc.login(email="ana@example.com", password="x"))["change_token"]
    svc.user_repo.get_by_id = AsyncMock(return_value=_row(status="suspended"))
    with pytest.raises(PasswordChangeTokenError):
        await svc.request_forced_password_change(token)


@pytest.mark.asyncio
async def test_wrong_code_never_touches_the_password():
    svc = _service(_row())
    token = (await svc.login(email="ana@example.com", password="x"))["change_token"]
    fake = MagicMock(consume_code=AsyncMock(return_value=False), apply_new_password=AsyncMock())
    with patch("app.modules.auth.services.password_change_service.get_password_change_service", return_value=fake):
        with pytest.raises(PasswordChangeCodeError):
            await svc.complete_forced_password_change(token, "000000", STRONG)
    fake.apply_new_password.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_forced_change_signs_in():
    svc = _service(_row())
    token = (await svc.login(email="ana@example.com", password="x"))["change_token"]
    fake = MagicMock(consume_code=AsyncMock(return_value=True), apply_new_password=AsyncMock(return_value=2))
    svc._finish_login = AsyncMock(return_value={"access_token": "a", "refresh_token": "r"})
    with patch("app.modules.auth.services.password_change_service.get_password_change_service", return_value=fake):
        out = await svc.complete_forced_password_change(token, "123456", STRONG)
    fake.consume_code.assert_awaited_once_with("ana@example.com", "123456")
    assert fake.apply_new_password.await_args.kwargs["reason"] == "forced_after_incident"
    assert out["access_token"] == "a"


# ------------------------------------------------------- code purpose binding
@pytest.mark.asyncio
async def test_registration_code_cannot_change_a_password():
    repo = PendingRegistrationRepository.__new__(PendingRegistrationRepository)
    repo.verify_code_and_get_data = AsyncMock(return_value={"registration_type": "user"})
    repo.delete_by_email = AsyncMock()
    assert await repo.consume_purpose_code("a@b.c", "123456", "password_change") is False
    repo.delete_by_email.assert_not_awaited()


@pytest.mark.asyncio
async def test_password_change_code_is_single_use():
    repo = PendingRegistrationRepository.__new__(PendingRegistrationRepository)
    repo.verify_code_and_get_data = AsyncMock(return_value={"registration_type": "password_change"})
    repo.delete_by_email = AsyncMock()
    assert await repo.consume_purpose_code("a@b.c", "123456", "password_change") is True
    repo.delete_by_email.assert_awaited_once_with("a@b.c")


# --------------------------------------------------------- apply_new_password
def _pcs(verify_same: bool):
    pcs = PasswordChangeService.__new__(PasswordChangeService)
    pcs.password_service = MagicMock()
    pcs.password_service.check_password_strength = MagicMock(
        side_effect=lambda p: {"valid": len(p) >= 12, "issues": [] if len(p) >= 12 else ["too short"]}
    )
    pcs.password_service.verify_password = AsyncMock(return_value=verify_same)
    pcs.password_service.hash_password = AsyncMock(return_value="$2b$12$new")
    pcs.user_repo = MagicMock(update_password=AsyncMock(return_value=True))
    pcs.session_repo = MagicMock(revoke_all_user_sessions=AsyncMock(return_value=3))
    pcs.token_repo = MagicMock(revoke_all_user_tokens=AsyncMock())
    return pcs


@pytest.mark.asyncio
async def test_weak_password_refused():
    pcs = _pcs(verify_same=False)
    with pytest.raises(PasswordPolicyError) as e:
        await pcs.apply_new_password({"id": USER_ID, "password_hash": "h"}, "short", reason="t")
    assert e.value.code == "WEAK_PASSWORD"
    pcs.user_repo.update_password.assert_not_awaited()


@pytest.mark.asyncio
async def test_reusing_the_exposed_password_refused():
    pcs = _pcs(verify_same=True)
    with pytest.raises(PasswordPolicyError) as e:
        await pcs.apply_new_password({"id": USER_ID, "password_hash": "h"}, STRONG, reason="t")
    assert e.value.code == "PASSWORD_REUSED"
    pcs.user_repo.update_password.assert_not_awaited()


@pytest.mark.asyncio
async def test_change_revokes_every_session_and_refresh_token():
    pcs = _pcs(verify_same=False)
    with patch("app.modules.auth.services.password_change_service.audit_auth_event", AsyncMock()) as audit:
        revoked = await pcs.apply_new_password({"id": USER_ID, "password_hash": "h"}, STRONG, reason="t")
    assert revoked == 3
    pcs.user_repo.update_password.assert_awaited_once_with(USER_ID, "$2b$12$new")
    pcs.session_repo.revoke_all_user_sessions.assert_awaited_once_with(USER_ID)
    pcs.token_repo.revoke_all_user_tokens.assert_awaited_once_with(USER_ID)
    assert audit.await_args.kwargs["action"] == "PASSWORD_CHANGED"


def test_update_password_lifts_flag_and_clears_reset_state():
    src = (BACKEND / "app/modules/users/repositories/user_repository.py").read_text(encoding="utf-8")
    body = src[src.index("async def update_password"):src.index("async def update_last_login")]
    for fragment in ("password_must_change = false", "password_changed_at = $2",
                     "password_reset_token = NULL", "failed_login_attempts = 0", "locked_until = NULL"):
        assert fragment in body, fragment


# ---------------------------------------------------- live token revocation
@pytest.mark.asyncio
async def test_revoke_all_sessions_blocks_live_access_tokens():
    repo = SessionRepository.__new__(SessionRepository)
    repo.db_manager = MagicMock(execute_query=AsyncMock(
        return_value=[{"access_token": "h1"}, {"access_token": None}, {"access_token": "h2"}]
    ))
    cache = MagicMock(mset=AsyncMock())
    with patch("app.core.cache.get_cache", return_value=cache):
        count = await repo.revoke_all_user_sessions(USER_ID)
    assert count == 3
    keys = sorted(k for c in cache.mset.await_args_list for k in c.args[0])
    assert keys == ["revoked:h1", "revoked:h2"]
    assert all(c.kwargs["ttl"] >= 3600 for c in cache.mset.await_args_list)


@pytest.mark.asyncio
async def test_revocation_keys_are_written_in_bounded_batches():
    repo = SessionRepository.__new__(SessionRepository)
    cache = MagicMock(mset=AsyncMock())
    hashes = [f"h{i}" for i in range(1201)]
    with patch("app.core.cache.get_cache", return_value=cache):
        await repo._cache_access_token_revocations(hashes)
    sizes = [len(c.args[0]) for c in cache.mset.await_args_list]
    assert sizes == [500, 500, 201]


# ------------------------------------------------- admin bulk action
@pytest.mark.asyncio
async def test_bulk_revocation_is_set_based_and_blocks_live_tokens():
    repo = SessionRepository.__new__(SessionRepository)
    repo.db_manager = MagicMock(execute_query=AsyncMock(
        return_value=[{"access_token": "a"}, {"access_token": "b"}]
    ))
    cache = MagicMock(mset=AsyncMock())
    with patch("app.core.cache.get_cache", return_value=cache):
        n = await repo.revoke_sessions_of_flagged_users(roles=["agent"], exclude_user_id=USER_ID)
    assert n == 2
    sql, *args = repo.db_manager.execute_query.await_args.args
    assert "FROM users u" in sql and "password_must_change = true" in sql
    assert args[2] == ["agent"] and args[3] == USER_ID
    assert sorted(cache.mset.await_args.args[0]) == ["revoked:a", "revoked:b"]


@pytest.mark.asyncio
async def test_bulk_refresh_token_revocation_uses_same_filter():
    from app.modules.auth.repositories.refresh_token_repository import RefreshTokenRepository
    repo = RefreshTokenRepository.__new__(RefreshTokenRepository)
    repo.db_manager = MagicMock(execute_command=AsyncMock(return_value="UPDATE 7"))
    assert await repo.revoke_tokens_of_flagged_users(roles=None, exclude_user_id=None) == 7
    sql, roles, exclude = repo.db_manager.execute_command.await_args.args
    assert "password_must_change = true" in sql and roles is None and exclude is None


def test_bulk_endpoint_signs_flagged_users_out():
    src = (BACKEND / "app/modules/admin/api/user_management_routes.py").read_text(encoding="utf-8")
    body = src.split("async def force_password_change_bulk", 1)[1].split("\n@router", 1)[0]
    assert "revoke_sessions_of_flagged_users" in body
    assert "revoke_tokens_of_flagged_users" in body


# ------------------------------------------------- middleware and refresh
@pytest.mark.asyncio
async def test_middleware_refuses_flagged_user():
    from app.modules.auth.middleware import auth_middleware as mw

    user = UserRepository()._map_to_model(_row())
    with patch.object(mw, "get_auth_service", return_value=MagicMock(
            validate_access_token=AsyncMock(return_value={"sub": USER_ID}))), \
         patch.object(mw, "get_user_repository", return_value=MagicMock(
            find_by_id=AsyncMock(return_value=user))):
        with pytest.raises(HTTPException) as e:
            await mw.get_current_user(SimpleNamespace(credentials="tok"))
    assert e.value.status_code == 403
    assert getattr(e.value, "error_code", None) is not None
    assert e.value.error_code.value == "ERR_PASSWORD_CHANGE_REQUIRED"


@pytest.mark.asyncio
async def test_refresh_refused_for_flagged_user():
    svc = _service(_row())
    svc.jwt_service = MagicMock(verify_refresh_token=MagicMock(return_value={"sub": USER_ID}))
    svc.token_repo.find_by_token = AsyncMock(return_value=SimpleNamespace(id="t", session_id="s"))
    svc.session_repo.find_by_id = AsyncMock(return_value=SimpleNamespace(status="active"))
    svc.user_repo.find_by_id = AsyncMock(return_value=UserRepository()._map_to_model(_row()))
    svc.token_repo.update_last_used = AsyncMock()
    with pytest.raises(Exception, match="Password change required"):
        await svc.refresh_tokens(refresh_token="r")
    svc.token_repo.update_last_used.assert_not_awaited()


# ------------------------------------------------------- data exposure
def test_two_factor_secret_never_serialized():
    user = UserRepository()._map_to_model(_row())
    assert user.two_factor_secret == "JBSWY3DPEHPK3PXP"  # still usable server-side
    for dumped in (user.model_dump(), user.model_dump(mode="json"), user.dict()):
        assert "two_factor_secret" not in dumped
        assert "two_factor_backup_codes" not in dumped
    assert "JBSWY3DPEHPK3PXP" not in user.model_dump_json()


# ------------------------------------------ password_service always awaited
ASYNC_PASSWORD_METHODS = {"verify_password", "hash_password"}


def _unawaited_calls(tree: ast.AST):
    awaited = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Await)}
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ASYNC_PASSWORD_METHODS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"password_service", "pwd_service"}
                and id(node) not in awaited):
            yield node.lineno


def test_password_service_coroutines_are_always_awaited():
    offenders = []
    for path in (BACKEND / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offenders += [f"{path.relative_to(BACKEND)}:{ln}" for ln in _unawaited_calls(tree)]
    assert not offenders, "PasswordService coroutine called without await: " + ", ".join(offenders)


# ------------------------------------------------------------ migration
def test_migration_338_is_replay_safe():
    sql = (BACKEND / "database/migrations/338_password_must_change.sql").read_text(encoding="utf-8")
    assert sql.count("ADD COLUMN IF NOT EXISTS") == 2
    assert "password_must_change = false" in sql  # UPDATE is a no-op on replay
    assert "password_changed_at IS NULL" in sql   # never re-flags a changed password


def test_routes_exist():
    from app.main import app
    from starlette.routing import Match

    def exists(path, method="POST"):
        scope = {"type": "http", "path": path, "method": method, "root_path": ""}
        return any(r.matches(scope)[0] == Match.FULL for r in app.router.routes)

    for path in ("/api/v1/auth/password/forced-change/request",
                 "/api/v1/auth/password/forced-change/confirm",
                 "/api/v1/admin/users/force-password-change",
                 f"/api/v1/admin/users/{USER_ID}/force-password-change"):
        assert exists(path), path


def test_admin_force_change_requires_permission():
    src = (BACKEND / "app/modules/admin/api/user_management_routes.py").read_text(encoding="utf-8")
    for fn in ("async def force_password_change_bulk", "async def force_password_change("):
        block = src[src.index(fn):src.index(fn) + 600]
        assert 'permission_required("user.suspend")' in block, fn


def test_auth_module_still_exports_singleton():
    assert callable(auth_mod.get_auth_service)
