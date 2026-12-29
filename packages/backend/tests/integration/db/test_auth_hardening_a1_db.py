# -*- coding: utf-8 -*-
"""
Auth hardening A1, against a real Postgres (rolled back): lockout backoff,
invitation rows, session revocation, e-mail verification of an existing
account. Plan: .claude/plans/AUTH_HARDENING_AND_MAP_2026-12-29.md
"""
import hashlib
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest

pytestmark = pytest.mark.asyncio


class _ConnDB:
    """db_manager facade bound to the test transaction."""

    def __init__(self, conn):
        self.c = conn

    async def execute_single(self, query, *args):
        return await self.c.fetchrow(query, *args)

    async def execute_query(self, query, *args):
        return await self.c.fetch(query, *args)

    async def execute_command(self, query, *args):
        return await self.c.execute(query, *args)

    async def execute_scalar(self, query, *args):
        return await self.c.fetchval(query, *args)

    @asynccontextmanager
    async def get_connection(self):
        yield self.c


async def _user(conn, *, verified=True, email=None):
    uid = uuid.uuid4()
    email = email or f"a1-{uid.hex[:10]}@facil-test.org"
    await conn.execute(
        """INSERT INTO users (id, email, password_hash, first_name, last_name, role, status, email_verified)
           VALUES ($1, $2, '!no-login', 'Ana', 'A1', 'citizen'::user_role_enum, 'active', $3)""",
        uid, email, verified,
    )
    return str(uid), email


def _user_repo(conn):
    from app.modules.users.repositories.user_repository import UserRepository
    repo = UserRepository()
    repo.db_manager = _ConnDB(conn)
    return repo


def _pending_repo(conn):
    from app.modules.auth.repositories.pending_registration_repository import PendingRegistrationRepository
    repo = PendingRegistrationRepository()
    repo.db_manager = _ConnDB(conn)
    return repo


# ------------------------------------------------------------------ lockout
async def _fail(repo, uid, times):
    out = None
    for _ in range(times):
        out = await repo.increment_failed_login(uid, "203.0.113.9")
    return out


async def test_an_expired_lock_keeps_the_counter_so_the_backoff_climbs(conn):
    repo = _user_repo(conn)
    uid, _ = await _user(conn)
    out = await _fail(repo, uid, 5)
    assert out["was_locked"] and out["failed_attempts"] == 5

    await conn.execute("UPDATE users SET locked_until = NOW() - INTERVAL '1 second' WHERE id = $1", uuid.UUID(uid))
    assert await repo.check_account_lockout(uid) is None
    # Former code reset the counter here, so the 6th failure started over at 1.
    assert await conn.fetchval("SELECT failed_login_attempts FROM users WHERE id = $1", uuid.UUID(uid)) == 5

    out = await _fail(repo, uid, 1)
    assert out["failed_attempts"] == 6
    minutes = (out["locked_until"] - datetime.now(timezone.utc)).total_seconds() / 60
    assert 4 < minutes <= 5


async def test_the_lock_is_capped_at_one_hour(conn):
    repo = _user_repo(conn)
    uid, _ = await _user(conn)
    await conn.execute(
        "UPDATE users SET failed_login_attempts = 11, last_failed_login_at = NOW() WHERE id = $1", uuid.UUID(uid))
    out = await _fail(repo, uid, 1)
    minutes = (out["locked_until"] - datetime.now(timezone.utc)).total_seconds() / 60
    assert out["failed_attempts"] == 12 and 59 < minutes <= 60


async def test_the_counter_restarts_after_a_day_without_failure(conn):
    repo = _user_repo(conn)
    uid, _ = await _user(conn)
    await conn.execute(
        """UPDATE users SET failed_login_attempts = 7, last_failed_login_at = NOW() - INTERVAL '25 hours'
           WHERE id = $1""", uuid.UUID(uid))
    out = await _fail(repo, uid, 1)
    assert out == {"failed_attempts": 1, "locked_until": None, "was_locked": False}


async def test_a_successful_login_clears_the_failure_time(conn):
    repo = _user_repo(conn)
    uid, _ = await _user(conn)
    await _fail(repo, uid, 2)
    assert await repo.reset_failed_login(uid)
    row = await conn.fetchrow(
        "SELECT failed_login_attempts, last_failed_login_at FROM users WHERE id = $1", uuid.UUID(uid))
    assert row["failed_login_attempts"] == 0 and row["last_failed_login_at"] is None


# -------------------------------------------------------------- invitations
async def test_an_anonymous_code_request_cannot_replace_a_valid_invitation(conn):
    from app.modules.auth.repositories.pending_registration_repository import InvitationPending

    repo = _pending_repo(conn)
    email = f"invitee-{uuid.uuid4().hex[:8]}@fixture.invalid"
    await repo.create_agent_invitation(email, "111111", {"first_name": "Eva"}, {"agent_type": "x"}, str(uuid.uuid4()))

    with pytest.raises(InvitationPending):
        await repo.create(email, "222222", expires_in_minutes=15)
    with pytest.raises(InvitationPending):
        await repo.create_purpose_code(email, "333333", "email_verify")

    row = await conn.fetchrow("SELECT metadata, verification_code FROM pending_registrations WHERE email = $1", email)
    assert '"registration_type": "agent"' in row["metadata"]
    assert row["verification_code"] == hashlib.sha256(b"111111").hexdigest()


async def test_an_expired_invitation_and_a_new_invitation_can_replace_it(conn):
    repo = _pending_repo(conn)
    email = f"invitee-{uuid.uuid4().hex[:8]}@fixture.invalid"
    await repo.create_admin_invitation(email, "111111", {"first_name": "Eva"}, str(uuid.uuid4()))
    await repo.create_admin_invitation(email, "444444", {"first_name": "Eva"}, str(uuid.uuid4()))  # re-invite
    assert await conn.fetchval(
        "SELECT verification_code FROM pending_registrations WHERE email = $1", email
    ) == hashlib.sha256(b"444444").hexdigest()

    await conn.execute("UPDATE pending_registrations SET expires_at = NOW() - INTERVAL '1 minute' WHERE email = $1", email)
    await repo.create(email, "555555", expires_in_minutes=15)
    assert await conn.fetchval(
        "SELECT COALESCE(metadata->>'registration_type', 'user') FROM pending_registrations WHERE email = $1", email
    ) == "user"


async def test_a_self_sign_up_code_still_replaces_the_previous_one(conn):
    repo = _pending_repo(conn)
    email = f"self-{uuid.uuid4().hex[:8]}@fixture.invalid"
    await repo.create(email, "111111")
    await repo.create(email, "222222")
    assert await conn.fetchval(
        "SELECT verification_code FROM pending_registrations WHERE email = $1", email
    ) == hashlib.sha256(b"222222").hexdigest()


# --------------------------------------------------------- session revoke
async def test_revoking_one_session_blocks_its_access_token(conn):
    from app.core.cache import get_cache
    from app.modules.auth.repositories.session_repository import SessionRepository
    from app.modules.auth.services.auth_service import AuthService
    from app.modules.auth.services.jwt_service import get_jwt_service

    uid, email = await _user(conn)
    token = get_jwt_service().create_access_token(subject=uid, user_data={"email": email, "role": "citizen"})
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    sid = await conn.fetchval(
        """INSERT INTO sessions (user_id, access_token, refresh_token, expires_at, status, context_data)
           VALUES ($1, $2, $3, NOW() + INTERVAL '1 day', 'active', '{}'::jsonb) RETURNING id""",
        uuid.UUID(uid), token_hash, uuid.uuid4().hex,
    )
    service = AuthService()
    assert await service.validate_access_token(token)

    assert await SessionRepository().revoke_session(str(sid), conn=conn) is True
    # Before: only the row was updated, the token kept working until it expired.
    assert await get_cache().get_shared(f"revoked:{token_hash}")
    assert await service.validate_access_token(token) is None
    assert await conn.fetchval("SELECT status::text FROM sessions WHERE id = $1", sid) == "revoked"


async def test_revoking_an_unknown_session_reports_it(conn):
    from app.modules.auth.repositories.session_repository import SessionRepository
    assert await SessionRepository().revoke_session(str(uuid.uuid4()), conn=conn) is False


# ------------------------------------------- e-mail verification (account)
async def test_an_unverified_account_verifies_with_the_code_it_was_sent(conn, monkeypatch):
    from unittest.mock import MagicMock

    from app.modules.auth.api import auth_routes
    from app.modules.auth.repositories import pending_registration_repository as pending_mod
    from app.modules.communications.services import email_service as email_mod
    from app.repositories import base as base_mod

    uid, email = await _user(conn, verified=False)
    monkeypatch.setattr(pending_mod, "db_manager", _ConnDB(conn))
    monkeypatch.setattr(base_mod, "db_manager", _ConnDB(conn))

    sent = {}
    mailer = MagicMock()
    mailer.send_verification_code.side_effect = lambda **kw: sent.update(kw) or True
    monkeypatch.setattr(email_mod, "get_email_service", lambda: mailer)

    async def account(_current):
        return dict(await conn.fetchrow("SELECT * FROM users WHERE id = $1", uuid.UUID(uid)))
    monkeypatch.setattr(auth_routes, "_verified_account", account)
    current = {"sub": uid, "email": email}

    resent = await auth_routes.resend_verification_email(current_user=current)
    assert resent.email == email
    code = sent["verification_code"]
    # Before: the stored SHA-256 hash was mailed instead of a code.
    assert code.isdigit() and len(code) == 6

    wrong = "000000" if code != "000000" else "111111"
    from app.core.errors import ErrorCode, TranslatedException
    with pytest.raises(TranslatedException) as exc:
        await auth_routes.verify_email(auth_routes.EmailVerifyRequest(verification_code=wrong), current_user=current)
    assert exc.value.error_code == ErrorCode.INVALID_VERIFICATION

    ok = await auth_routes.verify_email(auth_routes.EmailVerifyRequest(verification_code=code), current_user=current)
    assert ok.message == "Email verified successfully."
    assert await conn.fetchval("SELECT email_verified FROM users WHERE id = $1", uuid.UUID(uid)) is True
    assert await conn.fetchval("SELECT count(*) FROM pending_registrations WHERE email = $1", email) == 0


async def test_a_code_issued_for_another_purpose_does_not_verify_the_email(conn, monkeypatch):
    from app.modules.auth.api import auth_routes
    from app.modules.auth.repositories import pending_registration_repository as pending_mod

    uid, email = await _user(conn, verified=False)
    monkeypatch.setattr(pending_mod, "db_manager", _ConnDB(conn))
    await _pending_repo(conn).create_purpose_code(email, "123456", "password_change")

    async def account(_current):
        return dict(await conn.fetchrow("SELECT * FROM users WHERE id = $1", uuid.UUID(uid)))
    monkeypatch.setattr(auth_routes, "_verified_account", account)

    from app.core.errors import ErrorCode, TranslatedException
    with pytest.raises(TranslatedException) as exc:
        await auth_routes.verify_email(
            auth_routes.EmailVerifyRequest(verification_code="123456"), current_user={"sub": uid})
    assert exc.value.error_code == ErrorCode.INVALID_VERIFICATION
    assert await conn.fetchval("SELECT email_verified FROM users WHERE id = $1", uuid.UUID(uid)) is False
