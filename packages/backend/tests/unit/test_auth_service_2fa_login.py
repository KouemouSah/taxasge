"""
Unit tests for the 2FA login flow of AuthService (TASK-M01-013).

Contract pinned here (app/modules/auth/services/auth_service.py):
- login(): a 2FA user gets a 5-minute ``2fa_temp`` token and NO session, and
  the failed-login counter is only reset after the second factor;
- verify_2fa_login(): only a ``2fa_temp`` token is accepted, the code goes
  through TwoFactorService.verify_login_code, the account status is checked
  again after the code, and a forced password change still blocks the session;
- a ``2fa_temp`` token is never accepted as an access token.

Repositories and services are mocked: no DB, no Redis.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.modules.auth.services.auth_service import AuthService
from app.modules.auth.services.jwt_service import JWTService
from app.modules.users.models.user import UserRole, UserStatus

USER_ID = "11111111-2222-3333-4444-555555555555"
TWO_FACTOR_FACTORY = "app.modules.auth.services.two_factor_service.get_two_factor_service"


def _user(**overrides):
    data = dict(
        id=USER_ID,
        email="citizen@example.test",
        role=UserRole.citizen,
        status=UserStatus.active,
        two_factor_enabled=True,
        password_must_change=False,
    )
    data.update(overrides)
    return SimpleNamespace(**data)


def _row(**overrides):
    row = {
        "id": USER_ID,
        "email": "citizen@example.test",
        "password_hash": "$2b$12$hash",
        "role_id": "role-1",
        "status": UserStatus.active.value,
        "two_factor_enabled": True,
    }
    row.update(overrides)
    return row


def _temp_claims(**overrides):
    claims = {
        "sub": USER_ID,
        "email": "citizen@example.test",
        "type": "2fa_temp",
        "remember_me": True,
        "ip_address": "198.51.100.23",
        "user_agent": "pytest-agent",
    }
    claims.update(overrides)
    return claims


@pytest.fixture
def auth_service():
    service = AuthService()
    service.user_repo = AsyncMock()
    service.user_repo._map_to_model = MagicMock(return_value=_user())
    service.jwt_service = MagicMock()
    service.password_service = AsyncMock()
    service._finish_login = AsyncMock(return_value={"access_token": "session-token"})
    service._password_change_required = MagicMock(return_value={"password_change_required": True})
    return service


def _two_factor(valid: bool):
    tf = MagicMock()
    tf.verify_login_code = AsyncMock(return_value=valid)
    return tf


class TestVerify2FALogin:

    @pytest.mark.asyncio
    async def test_valid_code_completes_login_with_token_context(self, auth_service):
        auth_service.jwt_service.decode_token.return_value = _temp_claims()
        auth_service.user_repo.get_by_id.return_value = _row()
        tf = _two_factor(True)

        with patch(TWO_FACTOR_FACTORY, return_value=tf):
            result = await auth_service.verify_2fa_login("temp", "123456")

        assert result == {"access_token": "session-token"}
        tf.verify_login_code.assert_awaited_once_with(USER_ID, "123456")
        auth_service.user_repo.reset_failed_login.assert_awaited_once_with(USER_ID)
        kwargs = auth_service._finish_login.await_args.kwargs
        assert kwargs["audit_action"] == "LOGIN_SUCCESS_2FA"
        assert kwargs["remember_me"] is True
        assert kwargs["ip_address"] == "198.51.100.23"
        assert kwargs["user_agent"] == "pytest-agent"

    @pytest.mark.asyncio
    async def test_invalid_temp_token_rejected(self, auth_service):
        auth_service.jwt_service.decode_token.return_value = None

        with pytest.raises(Exception, match="Invalid or expired temporary token"):
            await auth_service.verify_2fa_login("bad", "123456")
        auth_service._finish_login.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("token_type", ["access", "refresh", "password_change"])
    async def test_other_token_types_rejected(self, auth_service, token_type):
        """A regular access/refresh token must not stand in for the 2FA step."""
        auth_service.jwt_service.decode_token.return_value = _temp_claims(type=token_type)

        with pytest.raises(Exception, match="Invalid or expired temporary token"):
            await auth_service.verify_2fa_login("token", "123456")
        auth_service.user_repo.get_by_id.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_2fa_not_enabled_rejected(self, auth_service):
        auth_service.jwt_service.decode_token.return_value = _temp_claims()
        auth_service.user_repo.get_by_id.return_value = _row(two_factor_enabled=False)

        with pytest.raises(Exception, match="2FA is not enabled"):
            await auth_service.verify_2fa_login("temp", "123456")

    @pytest.mark.asyncio
    async def test_invalid_code_creates_no_session(self, auth_service):
        auth_service.jwt_service.decode_token.return_value = _temp_claims()
        auth_service.user_repo.get_by_id.return_value = _row()

        with patch(TWO_FACTOR_FACTORY, return_value=_two_factor(False)):
            with pytest.raises(Exception, match="Invalid or expired 2FA code"):
                await auth_service.verify_2fa_login("temp", "000000")

        auth_service.user_repo.reset_failed_login.assert_not_awaited()
        auth_service._finish_login.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_account_suspended_during_window_rejected(self, auth_service):
        """Status can change during the 5-minute window: checked after the code."""
        auth_service.jwt_service.decode_token.return_value = _temp_claims()
        auth_service.user_repo.get_by_id.return_value = _row(status=UserStatus.suspended.value)

        with patch(TWO_FACTOR_FACTORY, return_value=_two_factor(True)):
            with pytest.raises(Exception, match="Account is not active"):
                await auth_service.verify_2fa_login("temp", "123456")

        auth_service._finish_login.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_forced_password_change_blocks_session(self, auth_service):
        """Migration 338: correct 2FA but password_must_change -> restricted token."""
        auth_service.jwt_service.decode_token.return_value = _temp_claims()
        auth_service.user_repo.get_by_id.return_value = _row()
        auth_service.user_repo._map_to_model.return_value = _user(password_must_change=True)

        with patch(TWO_FACTOR_FACTORY, return_value=_two_factor(True)):
            result = await auth_service.verify_2fa_login("temp", "123456")

        assert result == {"password_change_required": True}
        auth_service._finish_login.assert_not_awaited()


class TestLoginWith2FA:

    @pytest.mark.asyncio
    async def test_2fa_user_gets_temp_token_and_no_session(self, auth_service):
        auth_service.user_repo.find_by_email_with_password.return_value = _row()
        auth_service.user_repo.check_account_lockout.return_value = None
        auth_service.password_service.verify_password.return_value = True
        auth_service.jwt_service.create_access_token.return_value = "temp-token"

        result = await auth_service.login(
            "citizen@example.test", "pw", remember_me=True,
            ip_address="198.51.100.23", user_agent="pytest-agent",
        )

        assert result["requires_2fa"] is True
        assert result["temp_token"] == "temp-token"
        assert "access_token" not in result
        kwargs = auth_service.jwt_service.create_access_token.call_args.kwargs
        assert kwargs["user_data"]["type"] == "2fa_temp"
        assert kwargs["user_data"]["remember_me"] is True
        assert kwargs["expires_delta"] == timedelta(minutes=5)
        auth_service._finish_login.assert_not_awaited()
        # the counter is only reset once the second factor is verified
        auth_service.user_repo.reset_failed_login.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_user_without_2fa_logs_in_directly(self, auth_service):
        auth_service.user_repo.find_by_email_with_password.return_value = _row(two_factor_enabled=False)
        auth_service.user_repo.check_account_lockout.return_value = None
        auth_service.password_service.verify_password.return_value = True
        auth_service.user_repo._map_to_model.return_value = _user(two_factor_enabled=False)

        result = await auth_service.login("citizen@example.test", "pw")

        assert result == {"access_token": "session-token"}
        assert auth_service._finish_login.await_args.kwargs["audit_action"] == "LOGIN_SUCCESS"
        auth_service.jwt_service.create_access_token.assert_not_called()


class TestTempTokenIsolation:

    def test_2fa_temp_token_is_not_an_access_token(self):
        """The temp token is minted by create_access_token: its type must be
        overridden so verify_access_token (used by every authenticated route)
        rejects it. Otherwise the password alone would grant a session."""
        jwt_service = JWTService(secret_key="unit-test-secret-key-0123456789abcdef")
        token = jwt_service.create_access_token(
            subject=USER_ID,
            user_data={"email": "citizen@example.test", "type": "2fa_temp"},
            expires_delta=timedelta(minutes=5),
        )

        assert jwt_service.decode_token(token)["type"] == "2fa_temp"
        assert jwt_service.verify_access_token(token) is None
