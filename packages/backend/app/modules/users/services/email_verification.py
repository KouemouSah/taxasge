"""
E-mail verification for an EXISTING account, and the e-mail change notice.

An account whose address is not verified (e.g. after support changed it)
stays active and signed in; it verifies through POST /auth/email/resend then
POST /auth/email/verify. The code is a single-purpose code in
pending_registrations (hashed, 15 min, 5 attempts), like the password-change
code: it cannot be replayed for another flow.

Before: /auth/email/resend mailed the stored SHA-256 hash instead of a code,
/auth/email/verify looked up users.email_verification_code (never written),
and a support e-mail change put the account in pending_verification, which
cannot sign in, so the account was locked out for good.
"""
import secrets
from typing import Optional

from loguru import logger

from app.modules.auth.repositories.pending_registration_repository import PendingRegistrationRepository

EMAIL_VERIFY_PURPOSE = "email_verify"
EMAIL_VERIFY_TTL_MINUTES = 15


def mask_email(email: str) -> str:
    """j***@e***.com: enough for the owner to recognise, useless to a reader."""
    local, _, domain = (email or "").partition("@")
    if not domain:
        return "***"
    name, dot, tld = domain.rpartition(".")
    host = name or tld
    masked_domain = f"{host[:1]}***{dot}{tld}" if name else f"{host[:1]}***"
    return f"{local[:1]}***@{masked_domain}"


async def send_email_verification_code(email: str, first_name: Optional[str] = None) -> bool:
    """Issue a fresh code for ``email`` and mail it. Returns whether it was sent."""
    from app.modules.communications.services.email_service import get_email_service

    code = "".join(str(secrets.randbelow(10)) for _ in range(6))
    await PendingRegistrationRepository().create_purpose_code(
        email, code, EMAIL_VERIFY_PURPOSE, EMAIL_VERIFY_TTL_MINUTES,
    )
    from app.modules.communications.services.email_dispatch import deliver_auth as deliver
    return bool(await deliver(
        get_email_service().send_verification_code,
        to_email=email, verification_code=code, user_name=first_name,
    ))


async def consume_email_verification_code(email: str, code: str) -> bool:
    """True (and the code deleted) when ``code`` was issued for verifying ``email``."""
    return await PendingRegistrationRepository().consume_purpose_code(email, code, EMAIL_VERIFY_PURPOSE)


async def notify_previous_address(old_email: str, new_email: str, first_name: Optional[str], language: str = "es") -> bool:
    """Warn the previous address; a failure is logged, never raised."""
    from app.modules.communications.services.email_dispatch import deliver_auth as deliver
    from app.modules.communications.services.email_service import get_email_service

    try:
        return bool(await deliver(
            get_email_service().send_email_changed_notice,
            to_email=old_email,
            masked_new_email=mask_email(new_email),
            user_name=first_name,
            language=language if language in ("es", "fr", "en") else "es",
        ))
    except Exception as e:  # the change itself is already committed
        logger.error(f"E-mail change notice to the previous address failed: {type(e).__name__}")
        return False
