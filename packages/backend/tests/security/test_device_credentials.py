"""Biometric quick login without a password on the device (MobSF, migration 365).

Guarantees under test:
- the server keeps only the SHA-256 of a 256-bit device secret, 90-day TTL,
  at most MAX_ACTIVE live credentials per user (oldest revoked 'replaced');
- a credential is refused when unknown, revoked, expired, when the account is
  not active (revoked), when the password changed after issuance (revoked),
  when a forced change is pending or the account is locked;
- issuing one requires the CURRENT password; failures feed the lockout counter;
- a device login never skips 2FA and never answers differently per refusal;
- "log out everywhere", password changes and the admin force-logout revoke them;
- revocation by a user is restricted to their own credentials (SQL ownership).
"""
import hashlib
import inspect
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.auth.services import device_credential_service as dcs
from app.modules.auth.services.auth_service import AuthService
from app.modules.auth.services.device_credential_service import (
    MAX_ACTIVE,
    REVOKE_REASONS,
    TTL_DAYS,
    DeviceCredentialError,
    DeviceCredentialService,
    hash_secret,
)
from app.modules.auth.services.jwt_service import get_jwt_service
from app.modules.users.repositories.user_repository import UserRepository

BACKEND = Path(__file__).resolve().parents[2]
USER_ID = str(uuid.uuid4())
CRED_ID = uuid.uuid4()


# ------------------------------------------------------------------ fakes
HASH = "$2b$12$current"


class FakeConn:
    def __init__(self, row=None, user=None):
        self.row = row
        self.user = user if user is not None else {
            "password_hash": HASH, "status": "active", "password_must_change": False}
        self.calls = []

    async def execute(self, sql, *args):
        self.calls.append((" ".join(sql.split()), args))
        return "UPDATE 1"

    async def fetchrow(self, sql, *args):
        self.calls.append((" ".join(sql.split()), args))
        if "FROM users WHERE id = $1::uuid FOR UPDATE" in " ".join(sql.split()):
            return self.user
        return self.row

    async def fetchval(self, sql, *args):
        self.calls.append((" ".join(sql.split()), args))
        return CRED_ID

    @asynccontextmanager
    async def transaction(self):
        yield


class FakeDB:
    def __init__(self, conn, command_result="UPDATE 2"):
        self.conn = conn
        self.commands = []
        self.command_result = command_result

    @asynccontextmanager
    async def get_connection(self):
        yield self.conn

    async def execute_command(self, sql, *args):
        self.commands.append((" ".join(sql.split()), args))
        return self.command_result


def _cred_row(**over):
    now = datetime.now(timezone.utc)
    row = {
        "id": CRED_ID, "user_id": uuid.UUID(USER_ID),
        "created_at": now - timedelta(days=1), "expires_at": now + timedelta(days=89),
        "revoked_at": None, "user_status": "active", "password_changed_at": None,
        "password_must_change": False, "locked_until": None,
    }
    row.update(over)
    return row


def _revocations(conn):
    return [a for s, a in conn.calls if s.startswith("UPDATE device_credentials SET revoked_at")]


# ------------------------------------------------------------------ issue
@pytest.mark.asyncio
async def test_issue_stores_only_the_hash_of_a_256_bit_secret():
    conn = FakeConn()
    issued = await DeviceCredentialService(FakeDB(conn)).issue(USER_ID, "  Pixel 8  ", "10.0.0.1", HASH)

    assert len(issued.device_token) == 43  # token_urlsafe(32)
    insert = next(a for s, a in conn.calls if s.startswith("INSERT INTO device_credentials"))
    assert insert[1] == hashlib.sha256(issued.device_token.encode()).hexdigest()
    assert issued.device_token not in [str(x) for x in insert]
    assert insert[2] == "Pixel 8"
    created, expires = insert[4], insert[5]
    assert expires - created == timedelta(days=TTL_DAYS)
    assert issued.credential_id == str(CRED_ID)


@pytest.mark.asyncio
async def test_issue_locks_user_and_caps_active_credentials():
    conn = FakeConn()
    await DeviceCredentialService(FakeDB(conn)).issue(USER_ID, None, None, HASH)
    sqls = [s for s, _ in conn.calls]
    lock_i = next(i for i, s in enumerate(sqls) if "FROM users WHERE id = $1::uuid FOR UPDATE" in s)
    cap_i = next(i for i, s in enumerate(sqls) if "revoked_reason = 'replaced'" in s)
    ins_i = next(i for i, s in enumerate(sqls) if s.startswith("INSERT INTO device_credentials"))
    assert lock_i < cap_i < ins_i
    assert conn.calls[cap_i][1] == (USER_ID, MAX_ACTIVE - 1)
    assert "ORDER BY created_at DESC OFFSET $2" in sqls[cap_i]


@pytest.mark.asyncio
async def test_two_issues_never_share_a_secret():
    svc = DeviceCredentialService(FakeDB(FakeConn()))
    a = await svc.issue(USER_ID, None, None, HASH)
    b = await svc.issue(USER_ID, None, None, HASH)
    assert a.device_token != b.device_token


@pytest.mark.parametrize("user,code", [
    ({"password_hash": "$2b$12$changed", "status": "active", "password_must_change": False}, "PASSWORD_CHANGED"),
    ({"password_hash": HASH, "status": "suspended", "password_must_change": False}, "ACCOUNT_NOT_ACTIVE"),
    ({"password_hash": HASH, "status": "active", "password_must_change": True}, "ACCOUNT_NOT_ACTIVE"),
])
@pytest.mark.asyncio
async def test_issue_rechecks_the_account_under_the_lock(user, code):
    """A password change / suspension between the check and the insert wins."""
    conn = FakeConn(user=user)
    with pytest.raises(DeviceCredentialError) as exc:
        await DeviceCredentialService(FakeDB(conn)).issue(USER_ID, None, None, HASH)
    assert exc.value.code == code
    assert not any(s.startswith("INSERT INTO device_credentials") for s, _ in conn.calls)
    assert not any("'replaced'" in s for s, _ in conn.calls)


# ------------------------------------------------------------ authenticate
@pytest.mark.asyncio
async def test_valid_credential_is_looked_up_by_hash_and_touched():
    conn = FakeConn(_cred_row())
    out = await DeviceCredentialService(FakeDB(conn)).authenticate("s" * 43)
    assert out == {"credential_id": str(CRED_ID), "user_id": USER_ID}
    lookup = next(a for s, a in conn.calls if "WHERE dc.token_hash = $1" in s)
    assert lookup == (hash_secret("s" * 43),)
    assert any("SET last_used_at = now()" in s for s, _ in conn.calls)


@pytest.mark.parametrize("row,code,revoked_reason", [
    (None, "UNKNOWN", None),
    (_cred_row(revoked_at=datetime.now(timezone.utc)), "REVOKED", None),
    (_cred_row(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)), "EXPIRED", None),
    (_cred_row(user_status="suspended"), "ACCOUNT_NOT_ACTIVE", "account_blocked"),
    (_cred_row(user_status="deactivated"), "ACCOUNT_NOT_ACTIVE", "account_blocked"),
    (_cred_row(password_changed_at=datetime.now(timezone.utc)), "PASSWORD_CHANGED", "password_changed"),
    (_cred_row(password_must_change=True), "PASSWORD_CHANGE_REQUIRED", None),
    (_cred_row(locked_until=datetime.now(timezone.utc) + timedelta(minutes=5)), "ACCOUNT_LOCKED", None),
])
@pytest.mark.asyncio
async def test_refusals(row, code, revoked_reason):
    conn = FakeConn(row)
    with pytest.raises(DeviceCredentialError) as exc:
        await DeviceCredentialService(FakeDB(conn)).authenticate("t" * 43)
    assert exc.value.code == code
    assert not any("SET last_used_at" in s for s, _ in conn.calls)
    revs = _revocations(conn)
    if revoked_reason:
        assert revs == [(CRED_ID, revoked_reason)]
    else:
        assert revs == []


@pytest.mark.asyncio
async def test_password_changed_before_issuance_is_fine():
    row = _cred_row()
    row["password_changed_at"] = row["created_at"] - timedelta(days=3)
    out = await DeviceCredentialService(FakeDB(FakeConn(row))).authenticate("u" * 43)
    assert out["user_id"] == USER_ID


@pytest.mark.parametrize("token", ["", "x" * 129])
@pytest.mark.asyncio
async def test_malformed_token_never_reaches_the_database(token):
    conn = FakeConn(_cred_row())
    with pytest.raises(DeviceCredentialError):
        await DeviceCredentialService(FakeDB(conn)).authenticate(token)
    assert conn.calls == []


# ------------------------------------------------------------------ revoke
@pytest.mark.asyncio
async def test_revoke_one_is_restricted_to_owner():
    db = FakeDB(FakeConn(), command_result="UPDATE 1")
    assert await DeviceCredentialService(db).revoke_one(USER_ID, str(CRED_ID), "user") is True
    sql, args = db.commands[0]
    assert "WHERE id = $1::uuid AND user_id = $2::uuid AND revoked_at IS NULL" in sql
    assert args == (str(CRED_ID), USER_ID, "user")


@pytest.mark.asyncio
async def test_revoke_one_of_someone_else_reports_false():
    db = FakeDB(FakeConn(), command_result="UPDATE 0")
    assert await DeviceCredentialService(db).revoke_one(USER_ID, str(CRED_ID), "user") is False


@pytest.mark.asyncio
async def test_revoke_all_counts_and_rejects_unknown_reason():
    db = FakeDB(FakeConn(), command_result="UPDATE 3")
    svc = DeviceCredentialService(db)
    assert await svc.revoke_all(USER_ID, "logout_all") == 3
    with pytest.raises(ValueError):
        await svc.revoke_all(USER_ID, "whatever")
    with pytest.raises(ValueError):
        await svc.revoke_one(USER_ID, str(CRED_ID), "whatever")


@pytest.mark.asyncio
async def test_best_effort_hook_logs_but_does_not_raise():
    with patch.object(dcs.DeviceCredentialService, "revoke_all",
                      AsyncMock(side_effect=RuntimeError("db down"))), \
         patch.object(dcs.logger, "error") as log:
        await dcs.revoke_all_device_credentials(USER_ID, "password_changed")
    log.assert_called_once()


# ------------------------------------------------------------ AuthService
def _user_row(**over):
    now = datetime.now(timezone.utc)
    row = {
        "id": USER_ID, "email": "ana@example.com", "role": "citizen", "status": "active",
        "first_name": "Ana", "last_name": "Nguema", "created_at": now, "updated_at": now,
        "password_hash": "$2b$12$hash", "two_factor_enabled": False,
        "password_must_change": False, "role_id": None,
    }
    row.update(over)
    return row


def _auth(row):
    svc = AuthService.__new__(AuthService)
    svc.user_repo = MagicMock()
    svc.user_repo._map_to_model = UserRepository()._map_to_model
    svc.user_repo.get_by_id = AsyncMock(return_value=row)
    svc.user_repo.check_account_lockout = AsyncMock(return_value=None)
    svc.user_repo.increment_failed_login = AsyncMock(return_value={"was_locked": False})
    svc.user_repo.reset_failed_login = AsyncMock()
    svc.password_service = MagicMock()
    svc.password_service.verify_password = AsyncMock(return_value=True)
    svc.jwt_service = get_jwt_service()
    svc._audit_auth_event = AsyncMock()
    svc._finish_login = AsyncMock(return_value={"access_token": "a", "refresh_token": "r"})
    return svc


def _fake_dc(**methods):
    fake = MagicMock()
    for name, value in methods.items():
        setattr(fake, name, value)
    return patch.object(dcs, "get_device_credential_service", return_value=fake), fake


@pytest.mark.asyncio
async def test_enroll_wrong_password_feeds_lockout_and_issues_nothing():
    svc = _auth(_user_row())
    svc.password_service.verify_password = AsyncMock(return_value=False)
    p, fake = _fake_dc(issue=AsyncMock())
    with p, pytest.raises(DeviceCredentialError) as exc:
        await svc.enroll_device(USER_ID, "bad", None, ip_address="1.2.3.4")
    assert exc.value.code == "INVALID_PASSWORD"
    svc.user_repo.increment_failed_login.assert_awaited_once_with(user_id=USER_ID, ip_address="1.2.3.4")
    fake.issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_enroll_refused_while_locked_without_checking_password():
    svc = _auth(_user_row())
    svc.user_repo.check_account_lockout = AsyncMock(return_value=datetime.now(timezone.utc))
    p, fake = _fake_dc(issue=AsyncMock())
    with p, pytest.raises(DeviceCredentialError):
        await svc.enroll_device(USER_ID, "x", None)
    svc.password_service.verify_password.assert_not_awaited()
    fake.issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_enroll_with_current_password_issues():
    svc = _auth(_user_row())
    issued = dcs.IssuedCredential(str(CRED_ID), "tok", datetime.now(timezone.utc))
    p, fake = _fake_dc(issue=AsyncMock(return_value=issued))
    with p:
        out = await svc.enroll_device(USER_ID, "good", "Pixel", ip_address="1.2.3.4")
    assert out is issued
    fake.issue.assert_awaited_once_with(USER_ID, "Pixel", "1.2.3.4", "$2b$12$hash")
    svc.user_repo.reset_failed_login.assert_awaited_once()


@pytest.mark.asyncio
async def test_device_login_never_skips_2fa():
    svc = _auth(_user_row(two_factor_enabled=True))
    p, _ = _fake_dc(authenticate=AsyncMock(return_value={"credential_id": "c", "user_id": USER_ID}))
    with p:
        out = await svc.device_login("t" * 43)
    assert out["requires_2fa"] is True
    assert "access_token" not in out
    assert svc.jwt_service.decode_token(out["temp_token"])["type"] == "2fa_temp"
    svc._finish_login.assert_not_awaited()


@pytest.mark.asyncio
async def test_device_login_opens_session_with_distinct_audit():
    svc = _auth(_user_row())
    p, _ = _fake_dc(authenticate=AsyncMock(return_value={"credential_id": "c", "user_id": USER_ID}))
    with p:
        await svc.device_login("t" * 43, ip_address="1.2.3.4")
    kwargs = svc._finish_login.await_args.kwargs
    assert kwargs["audit_action"] == "LOGIN_DEVICE_SUCCESS"
    assert kwargs["remember_me"] is False


@pytest.mark.asyncio
async def test_device_login_refusal_is_audited_and_reraised():
    svc = _auth(_user_row())
    p, _ = _fake_dc(authenticate=AsyncMock(side_effect=DeviceCredentialError("REVOKED")))
    with p, pytest.raises(DeviceCredentialError):
        await svc.device_login("t" * 43)
    assert svc._audit_auth_event.call_args.kwargs["details"] == {"reason": "REVOKED"}
    svc._finish_login.assert_not_awaited()


@pytest.mark.asyncio
async def test_device_login_rechecks_status_on_user_row():
    svc = _auth(_user_row(status="suspended"))
    p, _ = _fake_dc(authenticate=AsyncMock(return_value={"credential_id": "c", "user_id": USER_ID}))
    with p, pytest.raises(DeviceCredentialError):
        await svc.device_login("t" * 43)
    svc._finish_login.assert_not_awaited()


@pytest.mark.asyncio
async def test_password_login_2fa_challenge_unchanged_after_refactor():
    svc = _auth(_user_row(two_factor_enabled=True))
    svc.user_repo.find_by_email_with_password = AsyncMock(return_value=_user_row(two_factor_enabled=True))
    out = await svc.login(email="ana@example.com", password="x")
    assert out["requires_2fa"] is True
    assert svc.jwt_service.decode_token(out["temp_token"])["type"] == "2fa_temp"


# ------------------------------------------------------------------ routes
@pytest.mark.asyncio
async def test_device_login_route_answers_the_same_401_for_every_refusal():
    from app.core.errors import TranslatedException
    from app.modules.auth.api import auth_routes as r
    req = MagicMock()
    req.headers = {}
    req.client.host = "1.2.3.4"
    for code in ("UNKNOWN", "REVOKED", "PASSWORD_CHANGED", "ACCOUNT_LOCKED"):
        svc = MagicMock()
        svc.device_login = AsyncMock(side_effect=DeviceCredentialError(code))
        with patch.object(r, "check_rate_limit", AsyncMock(return_value=(True, 9))), \
             patch.object(r, "get_auth_service", return_value=svc), \
             pytest.raises(TranslatedException) as exc:
            await r.device_login(r.DeviceLoginRequest(device_token="a" * 43), req)
        assert exc.value.error_code == r.ErrorCode.INVALID_CREDENTIALS


@pytest.mark.asyncio
async def test_device_login_route_is_rate_limited():
    from app.core.errors import TranslatedException
    from app.modules.auth.api import auth_routes as r
    req = MagicMock()
    req.headers = {}
    svc = MagicMock()
    svc.device_login = AsyncMock()
    with patch.object(r, "check_rate_limit", AsyncMock(return_value=(False, 0))), \
         patch.object(r, "get_auth_service", return_value=svc), \
         pytest.raises(TranslatedException):
        await r.device_login(r.DeviceLoginRequest(device_token="a" * 43), req)
    svc.device_login.assert_not_awaited()


def test_route_wiring():
    from app.modules.auth.api import auth_routes as r
    routes = {(m, rt.path): rt for rt in r.router.routes for m in rt.methods}
    enroll = routes[("POST", "/device-credentials")]
    revoke = routes[("DELETE", "/device-credentials/{credential_id}")]
    login = routes[("POST", "/device-login")]
    deps = lambda rt: {d.call for d in rt.dependant.dependencies}  # noqa: E731
    assert r.get_current_user in deps(enroll)
    assert r.get_current_user in deps(revoke)
    assert r.get_current_user not in deps(login)


def test_device_login_request_shape():
    from pydantic import ValidationError
    from app.modules.auth.api.auth_routes import DeviceLoginRequest
    for bad in ("short", "a" * 65, "a" * 42 + "!"):
        with pytest.raises(ValidationError):
            DeviceLoginRequest(device_token=bad)


# --------------------------------------------------------- revocation hooks
def test_global_signout_paths_revoke_device_credentials():
    logout_src = inspect.getsource(AuthService.logout)
    assert 'revoke_all(user_id, "logout_all")' in logout_src
    pwd = (BACKEND / "app/modules/auth/services/password_change_service.py").read_text(encoding="utf-8")
    assert 'revoke_all_device_credentials(user_id, "password_changed")' in pwd
    admin = (BACKEND / "app/modules/admin/api/user_management_routes.py").read_text(encoding="utf-8")
    assert 'revoke_all_device_credentials(user_id, "admin")' in admin


def test_sentry_scrubs_device_secret_bodies():
    main = (BACKEND / "app/main.py").read_text(encoding="utf-8")
    assert '"/auth/device-login", "/auth/device-credentials"' in main


# ------------------------------------------------------------------ migration
def test_migration_365_matches_service():
    sql = (BACKEND / "database/migrations/365_device_credentials.sql").read_text(encoding="utf-8")
    assert "token_hash      char(64) NOT NULL" in sql
    assert "CHECK (token_hash ~ '^[0-9a-f]{64}$')" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS idx_device_credentials_token_hash" in sql
    assert "REFERENCES users(id) ON DELETE CASCADE" in sql
    reasons = re.search(r"revoked_reason IN \(([^)]*)\)", sql).group(1)
    assert sorted(re.findall(r"'([a-z_]+)'", reasons)) == sorted(REVOKE_REASONS)
    assert "password" not in sql.split("CREATE TABLE")[1].split(");")[0].replace("password_changed", "")
