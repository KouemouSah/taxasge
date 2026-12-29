"""Single source of truth for setting a user's password.

Every path that changes a password goes through ``apply_new_password``:
self-service change (e-mail code), mandatory change after login (migration
338), reset by e-mail link and profile change. Before this module each route
did its own subset; none revoked live sessions, none rejected re-using the old
password, and /users/profile/change-password skipped the old-password check
(missing ``await``).

``apply_new_password`` guarantees, in this order:
  1. strength policy (PasswordService.check_password_strength, bcrypt 72 bytes);
  2. the new password differs from the current one;
  3. hash + UPDATE, which also lifts ``password_must_change``, stamps
     ``password_changed_at``, clears reset tokens and lockout counters;
  4. every session and refresh token revoked, live access tokens blocked in
     Redis (SessionRepository.revoke_all_user_sessions);
  5. an audit event.
"""
import secrets
from typing import Any, Dict, List, Optional

from loguru import logger

from app.modules.auth.repositories.pending_registration_repository import PendingRegistrationRepository
from app.modules.auth.repositories.session_repository import SessionRepository
from app.modules.auth.services.auth_audit import audit_auth_event
from app.modules.auth.services.password_service import get_password_service
from app.repositories.refresh_token_repository import RefreshTokenRepository
from app.repositories.user_repository import UserRepository

CODE_TTL_MINUTES = 10


class PasswordPolicyError(ValueError):
    """New password refused. ``code`` is stable for clients/i18n."""

    def __init__(self, code: str, issues: Optional[List[str]] = None):
        self.code = code
        self.issues = issues or []
        super().__init__(code if not self.issues else f"{code}: {', '.join(self.issues)}")


class PasswordChangeService:
    PURPOSE = PendingRegistrationRepository.PASSWORD_CHANGE_PURPOSE

    def __init__(self) -> None:
        self.user_repo = UserRepository()
        self.session_repo = SessionRepository()
        self.token_repo = RefreshTokenRepository()
        self.pending_repo = PendingRegistrationRepository()
        self.password_service = get_password_service()

    # ------------------------------------------------------------------ codes
    @staticmethod
    def _new_code() -> str:
        return "".join(str(secrets.randbelow(10)) for _ in range(6))

    async def send_change_code(self, user: Dict[str, Any]) -> str:
        """E-mail a single-purpose 6-digit code to the account. Returns the e-mail."""
        email = user["email"]
        code = self._new_code()
        await self.pending_repo.create_purpose_code(email, code, self.PURPOSE, CODE_TTL_MINUTES)

        from app.config import get_settings
        from app.modules.communications.services.email_service import EmailService

        from app.modules.communications.services.email_dispatch import deliver_auth as deliver

        settings = get_settings()
        service = EmailService(
            smtp_host=settings.SMTP_HOST,
            smtp_port=settings.SMTP_PORT,
            smtp_username=settings.SMTP_USERNAME,
            smtp_password=settings.SMTP_PASSWORD,
            smtp_use_tls=settings.SMTP_USE_TLS,
            smtp_from_email=settings.SMTP_FROM_EMAIL,
            smtp_from_name=settings.SMTP_FROM_NAME,
        )
        sent = await deliver(
            service.send_verification_code,
            to_email=email,
            verification_code=code,
            user_name=user.get("first_name"),
        )
        if sent:
            logger.info(f"Password change code sent to user {user.get('id')}")
        else:
            logger.error(f"Password change code NOT sent to user {user.get('id')} (SMTP refused)")
        return email

    async def consume_code(self, email: str, code: str) -> bool:
        return await self.pending_repo.consume_purpose_code(email, code, self.PURPOSE)

    # --------------------------------------------------------------- password
    async def apply_new_password(
        self,
        user: Dict[str, Any],
        new_password: str,
        *,
        reason: str,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> int:
        """Set the password (see module docstring). ``user`` must carry
        ``id`` and ``password_hash``. Returns the number of sessions revoked.

        Raises PasswordPolicyError (WEAK_PASSWORD / PASSWORD_REUSED) or
        RuntimeError if the row could not be updated.
        """
        check = self.password_service.check_password_strength(new_password)
        if not check["valid"]:
            raise PasswordPolicyError("WEAK_PASSWORD", check["issues"])

        current_hash = user.get("password_hash")
        if current_hash and await self.password_service.verify_password(new_password, current_hash):
            raise PasswordPolicyError("PASSWORD_REUSED")

        new_hash = await self.password_service.hash_password(new_password)
        user_id = str(user["id"])
        if not await self.user_repo.update_password(user_id, new_hash):
            raise RuntimeError("password update failed")

        revoked = await self.session_repo.revoke_all_user_sessions(user_id)
        await self.token_repo.revoke_all_user_tokens(user_id)

        await audit_auth_event(
            action="PASSWORD_CHANGED",
            user_id=user_id,
            ip_address=ip_address,
            user_agent=user_agent,
            details={"reason": reason, "sessions_revoked": revoked},
        )
        logger.info(f"Password changed for user {user_id} ({reason}), {revoked} session(s) revoked")
        return revoked


_instance: Optional[PasswordChangeService] = None


def get_password_change_service() -> PasswordChangeService:
    global _instance
    if _instance is None:
        _instance = PasswordChangeService()
    return _instance
