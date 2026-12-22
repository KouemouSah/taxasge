"""Device credentials — biometric quick login without a password on the device.

The mobile app used to keep the user's password in the keystore and replay a
password login after a fingerprint check. It now keeps a random device secret
issued here (migration 365). Only its SHA-256 is stored server side.

Rules (each one tested in tests/security/test_device_credentials.py):
  * issued only after the CURRENT password is re-checked (step-up), failures
    feed the normal lockout counter;
  * 256-bit secret, 90-day TTL, at most MAX_ACTIVE per user (the oldest is
    revoked 'replaced');
  * rejected once revoked / expired, when the account is not active or
    locked, when the password changed after issuance (revoked
    'password_changed') or a forced change is pending;
  * never skips 2FA: the caller (AuthService.device_login) applies the same
    second-factor rule as a password login;
  * revoked by the user, by "log out everywhere", by the admin force-logout
    and by every password change.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

from loguru import logger

from app.database.connection import db_manager

TTL_DAYS = 90
MAX_ACTIVE = 5
SECRET_BYTES = 32  # token_urlsafe(32) -> 43 characters

REVOKE_REASONS = (
    "user", "sign_out", "logout_all", "admin", "password_changed",
    "replaced", "account_blocked",
)


class DeviceCredentialError(Exception):
    """Credential refused. ``code`` is internal (logs/audit); clients only ever
    get the generic invalid-credentials answer."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class IssuedCredential:
    credential_id: str
    device_token: str
    expires_at: datetime


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


class DeviceCredentialService:
    """Persistence + validation of device credentials (asyncpg, no ORM)."""

    def __init__(self, db=None):
        self.db = db or db_manager

    # ------------------------------------------------------------ issue
    async def issue(
        self,
        user_id: str,
        device_label: Optional[str],
        ip_address: Optional[str],
        verified_password_hash: str,
    ) -> IssuedCredential:
        """Create a credential for a user whose password was just re-checked.

        ``verified_password_hash`` is the hash the caller verified. It is
        compared again under the user row lock: a password change, suspension
        or forced-change flag landing between the check and this insert
        refuses the issuance (no credential outliving the password)."""
        secret = secrets.token_urlsafe(SECRET_BYTES)
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(days=TTL_DAYS)
        label = (device_label or "").strip()[:100] or None
        async with self.db.get_connection() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL lock_timeout = '3s'")
                # Serialise concurrent enrolments of one user (cap stays exact)
                # and re-check the account under the lock (TOCTOU).
                current = await conn.fetchrow(
                    """SELECT password_hash, status::text AS status, password_must_change
                         FROM users WHERE id = $1::uuid FOR UPDATE""",
                    user_id,
                )
                if current is None:
                    raise DeviceCredentialError("UNKNOWN_USER")
                if current["password_hash"] != verified_password_hash:
                    raise DeviceCredentialError("PASSWORD_CHANGED")
                if current["status"] != "active" or current["password_must_change"]:
                    raise DeviceCredentialError("ACCOUNT_NOT_ACTIVE")
                # Keep at most MAX_ACTIVE - 1 before the insert: revoke the oldest.
                await conn.execute(
                    """
                    UPDATE device_credentials
                       SET revoked_at = now(), revoked_reason = 'replaced'
                     WHERE id IN (
                        SELECT id FROM device_credentials
                         WHERE user_id = $1::uuid AND revoked_at IS NULL
                         ORDER BY created_at DESC
                         OFFSET $2)
                    """,
                    user_id, MAX_ACTIVE - 1,
                )
                cred_id = await conn.fetchval(
                    """
                    INSERT INTO device_credentials
                        (user_id, token_hash, device_label, created_ip, created_at, expires_at)
                    VALUES ($1::uuid, $2, $3, $4, $5, $6)
                    RETURNING id
                    """,
                    user_id, hash_secret(secret), label,
                    (ip_address or None) and ip_address[:64], now, expires_at,
                )
        return IssuedCredential(str(cred_id), secret, expires_at)

    # ------------------------------------------------------------ verify
    async def authenticate(self, device_token: str) -> Dict[str, Any]:
        """Return the owner's raw user row, or raise DeviceCredentialError."""
        if not device_token or len(device_token) > 128:
            raise DeviceCredentialError("MALFORMED")
        async with self.db.get_connection() as conn:
            row = await conn.fetchrow(
                """
                SELECT dc.id, dc.user_id, dc.created_at, dc.expires_at, dc.revoked_at,
                       u.status::text AS user_status, u.password_changed_at,
                       u.password_must_change, u.locked_until
                  FROM device_credentials dc
                  JOIN users u ON u.id = dc.user_id
                 WHERE dc.token_hash = $1
                """,
                hash_secret(device_token),
            )
            if row is None:
                raise DeviceCredentialError("UNKNOWN")
            if row["revoked_at"] is not None:
                raise DeviceCredentialError("REVOKED")
            now = datetime.now(timezone.utc)
            if row["expires_at"] <= now:
                raise DeviceCredentialError("EXPIRED")
            if row["user_status"] != "active":
                await self._revoke_row(conn, row["id"], "account_blocked")
                raise DeviceCredentialError("ACCOUNT_NOT_ACTIVE")
            if row["password_changed_at"] is not None and row["password_changed_at"] > row["created_at"]:
                await self._revoke_row(conn, row["id"], "password_changed")
                raise DeviceCredentialError("PASSWORD_CHANGED")
            if row["password_must_change"]:
                raise DeviceCredentialError("PASSWORD_CHANGE_REQUIRED")
            if row["locked_until"] is not None and row["locked_until"] > now:
                raise DeviceCredentialError("ACCOUNT_LOCKED")
            await conn.execute(
                "UPDATE device_credentials SET last_used_at = now() WHERE id = $1", row["id"])
            return {"credential_id": str(row["id"]), "user_id": str(row["user_id"])}

    # ------------------------------------------------------------ revoke
    @staticmethod
    async def _revoke_row(conn, cred_id, reason: str) -> None:
        await conn.execute(
            """UPDATE device_credentials SET revoked_at = now(), revoked_reason = $2
                WHERE id = $1 AND revoked_at IS NULL""",
            cred_id, reason,
        )

    async def revoke_one(self, user_id: str, credential_id: str, reason: str) -> bool:
        """Revoke one credential of ``user_id`` (ownership enforced in SQL)."""
        if reason not in REVOKE_REASONS:
            raise ValueError(reason)
        result = await self.db.execute_command(
            """UPDATE device_credentials SET revoked_at = now(), revoked_reason = $3
                WHERE id = $1::uuid AND user_id = $2::uuid AND revoked_at IS NULL""",
            credential_id, user_id, reason,
        )
        return str(result).endswith(" 1")

    async def revoke_all(self, user_id: str, reason: str) -> int:
        if reason not in REVOKE_REASONS:
            raise ValueError(reason)
        result = await self.db.execute_command(
            """UPDATE device_credentials SET revoked_at = now(), revoked_reason = $2
                WHERE user_id = $1::uuid AND revoked_at IS NULL""",
            user_id, reason,
        )
        try:
            return int(str(result).split()[-1])
        except (ValueError, IndexError):
            return 0


async def revoke_all_device_credentials(user_id: str, reason: str) -> None:
    """Best-effort hook for the global sign-out paths.

    A password change also invalidates every credential through the
    password_changed_at check, so a failure here never leaves one usable after
    a password change; it is logged, never swallowed silently."""
    try:
        await DeviceCredentialService().revoke_all(str(user_id), reason)
    except Exception as e:  # noqa: BLE001 — logged, the caller's revocation must complete
        logger.error(f"Device credential revocation failed for {user_id}: {e}")


_service: Optional[DeviceCredentialService] = None


def get_device_credential_service() -> DeviceCredentialService:
    global _service
    if _service is None:
        _service = DeviceCredentialService()
    return _service
