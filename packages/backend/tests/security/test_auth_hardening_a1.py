# -*- coding: utf-8 -*-
"""
Auth hardening A1 (2026-12-29), without a database.
Plan: .claude/plans/AUTH_HARDENING_AND_MAP_2026-12-29.md

- D1: the revocation TTL no longer crashes on a naive datetime (logout
  wrote no revocation key, the token worked up to 60 min after logout);
- D2: a Redis outage is visible to callers: revocation falls back to the
  session row, rate limits fall back to a per-instance counter instead of
  refusing everybody, and a down Redis is skipped for a cooldown;
- D6: an unknown e-mail costs the same bcrypt work as a wrong password;
- D10: the anonymous code request answers the same and sends nothing when a
  valid invitation exists;
- N1/N2: no own status, no own e-mail change (both routes); a support e-mail
  change keeps the account active, sends a code to the new address and warns
  the previous one.
"""
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core import cache as cache_mod
from app.core.errors import ErrorCode, TranslatedException

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------- D1
async def test_remaining_time_of_a_token_is_computed_not_crashing():
    from app.modules.auth.services.jwt_service import get_jwt_service

    jwt = get_jwt_service()
    token = jwt.create_access_token(subject=str(uuid.uuid4()), expires_delta=timedelta(minutes=10))
    remaining = jwt.get_remaining_time(token)  # TypeError (naive - aware) before
    assert remaining is not None and 9 * 60 < remaining.total_seconds() <= 10 * 60


async def test_logout_writes_the_revocation_key_with_the_token_lifetime(monkeypatch):
    from app.modules.auth.services.auth_service import AuthService
    from app.modules.auth.services.jwt_service import get_jwt_service

    fake = MagicMock()
    fake.set = AsyncMock()
    monkeypatch.setattr(cache_mod, "get_cache", lambda: fake)
    token = get_jwt_service().create_access_token(subject=str(uuid.uuid4()), expires_delta=timedelta(minutes=10))

    service = AuthService.__new__(AuthService)
    service.jwt_service = get_jwt_service()
    await service._cache_token_revocation(token)

    fake.set.assert_awaited_once()
    key, value = fake.set.await_args.args[:2]
    assert key.startswith("revoked:") and value == "1"
    assert 10 * 60 < fake.set.await_args.kwargs["ttl"] <= 11 * 60


# ---------------------------------------------------------------------- D2
class _BrokenClient:
    def __init__(self):
        self.calls = 0

    async def get(self, key):
        self.calls += 1
        raise ConnectionError("redis down")

    def pipeline(self, transaction=True):
        raise ConnectionError("redis down")


def _hybrid_with_broken_redis():
    cache = cache_mod.HybridCache(redis_url=None)
    redis = cache_mod.RedisCache("redis://unused")
    redis._client = _BrokenClient()
    cache._redis_cache = redis
    cache._use_redis = True
    return cache, redis


async def test_shared_read_raises_when_redis_cannot_answer():
    cache, _ = _hybrid_with_broken_redis()
    with pytest.raises(cache_mod.CacheUnavailable):
        await cache.get_shared("revoked:x")
    # the legacy read still answers None for ordinary cache users
    assert await cache.get("menu:x") is None


async def test_a_failed_redis_is_skipped_during_the_cooldown():
    cache, redis = _hybrid_with_broken_redis()
    with pytest.raises(cache_mod.CacheUnavailable):
        await cache.get_shared("k")
    calls = redis._client.calls
    with pytest.raises(cache_mod.CacheUnavailable):
        await cache.get_shared("k")
    assert redis._client.calls == calls  # no second timeout within the cooldown
    redis._down_until = time.monotonic() - 1
    with pytest.raises(cache_mod.CacheUnavailable):
        await cache.get_shared("k")
    assert redis._client.calls == calls + 1  # retried after the cooldown


async def test_rate_limits_fall_back_to_a_local_counter_instead_of_refusing_everyone(monkeypatch):
    cache, _ = _hybrid_with_broken_redis()
    monkeypatch.setattr(cache_mod, "get_cache", lambda: cache)
    results = [await cache_mod.check_rate_limit("1.2.3.4", "/auth/login", 3, 60) for _ in range(4)]
    # Before: incr answered 0 on failure and every request got a 429.
    assert [allowed for allowed, _ in results] == [True, True, True, False]


async def test_the_local_window_counter_expires():
    mem = cache_mod.InMemoryCache()
    assert [await mem.incr_window("k", 60) for _ in range(3)] == [1, 2, 3]
    mem._cache["k"].expires_at -= timedelta(seconds=61)
    assert await mem.incr_window("k", 60) == 1


async def _validate_during_outage(monkeypatch, session):
    from app.modules.auth.services.auth_service import AuthService
    from app.modules.auth.services.jwt_service import get_jwt_service

    cache, _ = _hybrid_with_broken_redis()
    monkeypatch.setattr(cache_mod, "get_cache", lambda: cache)
    service = AuthService.__new__(AuthService)
    service.jwt_service = get_jwt_service()
    service.session_repo = MagicMock()
    service.session_repo.find_by_access_token = AsyncMock(return_value=session)
    token = service.jwt_service.create_access_token(subject=str(uuid.uuid4()), user_data={"role": "citizen"})
    return await service.validate_access_token(token), service


async def test_a_revoked_session_is_refused_while_redis_is_down(monkeypatch):
    result, service = await _validate_during_outage(monkeypatch, None)
    assert result is None
    service.session_repo.find_by_access_token.assert_awaited()


async def test_an_active_session_still_works_while_redis_is_down(monkeypatch):
    result, _ = await _validate_during_outage(monkeypatch, SimpleNamespace(status="active", id="s"))
    assert result is not None


# ---------------------------------------------------------------------- D6
async def test_an_unknown_email_costs_a_bcrypt_verification():
    from app.modules.auth.services.auth_service import AuthService

    service = AuthService.__new__(AuthService)
    service.user_repo = MagicMock()
    service.user_repo.find_by_email_with_password = AsyncMock(return_value=None)
    service.password_service = MagicMock()
    service.password_service.verify_against_dummy = AsyncMock()
    with pytest.raises(Exception, match="Invalid email or password"):
        await service.login(email="nobody@facil-test.org", password="x" * 12)
    service.password_service.verify_against_dummy.assert_awaited_once_with("x" * 12)


async def test_the_dummy_verification_uses_a_real_hash_once():
    from app.modules.auth.services.password_service import PasswordService

    svc = PasswordService(rounds=4)
    await svc.verify_against_dummy("whatever")
    first = svc._dummy_hash
    await svc.verify_against_dummy("again")
    assert first and first.startswith("$2") and svc._dummy_hash == first


# --------------------------------------------------------------------- D10
async def test_code_request_for_an_invited_email_answers_the_same_and_sends_nothing(monkeypatch):
    from app.modules.auth.api import auth_routes
    from app.modules.auth.repositories import pending_registration_repository as pending_mod
    from app.modules.communications.services import email_service as email_mod
    from app.repositories import user_repository as legacy_user_repo
    from app.utils import email_validator as validator_mod

    monkeypatch.setattr(auth_routes, "check_rate_limit", AsyncMock(return_value=(True, 2)))
    async def _valid(e):
        return True, ""
    monkeypatch.setattr(validator_mod.EmailValidator, "validate_email", staticmethod(_valid))
    monkeypatch.setattr(legacy_user_repo.UserRepository, "find_by_email", AsyncMock(return_value=None))
    monkeypatch.setattr(pending_mod.PendingRegistrationRepository, "create",
                        AsyncMock(side_effect=pending_mod.InvitationPending()))
    sender = MagicMock(return_value=True)
    monkeypatch.setattr(email_mod.EmailService, "send_verification_code", sender)

    req = auth_routes.RequestVerificationRequest(email="invitee@facil-test.org")
    resp = await auth_routes.request_verification_code(req, SimpleNamespace(headers={}, client=None))
    assert resp.email == "invitee@facil-test.org" and resp.expires_in == 900
    sender.assert_not_called()


# ------------------------------------------------------------------- N1/N2
def test_self_update_drops_status_and_refuses_a_new_email():
    from app.modules.users.services.self_update import strip_self_protected_fields

    out = strip_self_protected_fields(
        {"first_name": "Ana", "status": "active", "city": None, "email": "ANA@facil-test.org"},
        "ana@facil-test.org",
    )
    assert out == {"first_name": "Ana"}
    with pytest.raises(TranslatedException) as exc:
        strip_self_protected_fields({"email": "thief@facil-test.org"}, "ana@facil-test.org")
    assert exc.value.status_code == 403 and exc.value.error_code == ErrorCode.SELF_EMAIL_CHANGE_FORBIDDEN


def _me(**kw):
    base = dict(id=str(uuid.uuid4()), email="ana@facil-test.org", first_name="Ana", preferred_language="fr")
    base.update(kw)
    return SimpleNamespace(**base)


async def test_profile_route_refuses_an_email_change(monkeypatch):
    import importlib

    from app.modules.users.models.user import UserUpdate
    user_routes = importlib.import_module("app.modules.users.api.user_routes")

    update = AsyncMock()
    monkeypatch.setattr(user_routes.user_repository, "update", update)
    with pytest.raises(TranslatedException) as exc:
        await user_routes.update_user_profile(
            UserUpdate(email="thief@facil-test.org"), credentials=None, current_user=_me())
    assert exc.value.error_code == ErrorCode.SELF_EMAIL_CHANGE_FORBIDDEN
    update.assert_not_awaited()


async def _admin_update(monkeypatch, me, target_id, payload, *, can_update_any=True, target=None):
    import importlib

    from app.modules.users.models.user import UserUpdate
    routes = importlib.import_module("app.modules.admin.api.user_management_routes")

    repo = MagicMock()
    repo.find_by_id = AsyncMock(return_value=target or me)
    repo.find_by_email = AsyncMock(return_value=None)
    repo.update = AsyncMock(return_value=SimpleNamespace(dict=lambda: {"id": target_id}))
    repo.log_user_activity = AsyncMock()
    monkeypatch.setattr(routes, "user_repository", repo)
    perm = MagicMock()
    perm.has_permission = AsyncMock(return_value=can_update_any)
    from app.modules.permissions.services import permission_service as perm_mod
    monkeypatch.setattr(perm_mod, "create_permission_service", lambda db: perm)
    await routes.update_user(user_id=target_id, user_update=UserUpdate(**payload), current_user=me, db=None)
    return repo


async def test_a_user_cannot_set_their_own_status_through_the_admin_route(monkeypatch):
    me = _me()
    repo = await _admin_update(monkeypatch, me, me.id, {"status": "deactivated", "city": "Bata"},
                               can_update_any=False)
    # Before: the status check ran only when the target was someone else.
    assert repo.update.await_args.args[1] == {"city": "Bata"}


async def test_a_user_cannot_change_their_own_email_through_the_admin_route(monkeypatch):
    me = _me()
    with pytest.raises(TranslatedException) as exc:
        await _admin_update(monkeypatch, me, me.id, {"email": "thief@facil-test.org"})
    assert exc.value.error_code == ErrorCode.SELF_EMAIL_CHANGE_FORBIDDEN


async def test_support_email_change_keeps_the_account_active_and_warns_the_old_address(monkeypatch):
    from app.modules.users.services import email_verification as ev

    sent_code = AsyncMock(return_value=True)
    warned = AsyncMock(return_value=True)
    monkeypatch.setattr(ev, "send_email_verification_code", sent_code)
    monkeypatch.setattr(ev, "notify_previous_address", warned)

    admin = _me(email="admin@facil-test.org")
    target = _me(email="old@facil-test.org", first_name="Eva", preferred_language="en")
    repo = await _admin_update(monkeypatch, admin, target.id, {"email": "new@facil-test.org"}, target=target)

    applied = repo.update.await_args.args[1]
    # Before: status=pending_verification, which cannot sign in, so the account
    # could never reach the verification endpoints.
    assert "status" not in applied and applied["email_verified"] is False
    assert applied["email"] == "new@facil-test.org"
    sent_code.assert_awaited_once_with("new@facil-test.org", "Eva")
    warned.assert_awaited_once_with("old@facil-test.org", "new@facil-test.org", "Eva", "en")


def test_the_previous_address_sees_a_masked_new_address():
    from app.modules.users.services.email_verification import mask_email

    assert mask_email("jose.obiang@gmail.com") == "j***@g***.com"
    assert mask_email("x@localhost") == "x***@l***"
    assert mask_email("broken") == "***"
