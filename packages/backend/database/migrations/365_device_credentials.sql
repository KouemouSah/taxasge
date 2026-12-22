-- ============================================================================
-- 365 — Device credentials for biometric quick login (MobSF: no password on
-- the device).
--
-- The citizen app stored the user's e-mail AND PASSWORD in the device
-- keystore to replay a password login after a fingerprint check. A device
-- compromise (rooted phone, keystore extraction, backup leak) exposed a
-- password that never expires and is often reused elsewhere.
--
-- Replacement: a random device secret (256 bits) issued by the server after a
-- password re-check, stored on the device behind the OS biometric gate.
-- Only its SHA-256 is kept here. It can only open a session for its owner and:
--   * expires (90 days, set by the service),
--   * is revoked by the user (disable / sign-out), by "log out everywhere",
--     by the admin force-logout, and implicitly by any password change
--     (rejected when users.password_changed_at > created_at),
--   * never bypasses 2FA, suspension, lockout or a pending forced change.
--
-- Idempotent: safe to run twice.
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS device_credentials (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id         uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash      char(64) NOT NULL,
    device_label    varchar(100),
    created_ip      varchar(64),
    created_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz NOT NULL,
    last_used_at    timestamptz,
    revoked_at      timestamptz,
    revoked_reason  varchar(32),
    CONSTRAINT dc_token_hash_format CHECK (token_hash ~ '^[0-9a-f]{64}$'),
    CONSTRAINT dc_expiry_after_creation CHECK (expires_at > created_at),
    CONSTRAINT dc_revocation_consistent CHECK (
        (revoked_at IS NULL AND revoked_reason IS NULL)
        OR (revoked_at IS NOT NULL AND revoked_reason IN (
            'user', 'sign_out', 'logout_all', 'admin', 'password_changed',
            'replaced', 'account_blocked')))
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_device_credentials_token_hash
    ON device_credentials (token_hash);
CREATE INDEX IF NOT EXISTS idx_device_credentials_user_active
    ON device_credentials (user_id, created_at) WHERE revoked_at IS NULL;

COMMENT ON TABLE device_credentials IS
    'Biometric quick-login secrets (SHA-256 only). Never a password; revocable; 90-day TTL.';
COMMENT ON COLUMN device_credentials.token_hash IS
    'SHA-256 hex of the device secret; the secret itself is shown once and never stored';

COMMIT;
