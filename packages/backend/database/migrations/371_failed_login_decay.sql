-- =============================================================================
-- Migration 371: failed-login counter that survives a lock and decays (A1)
-- =============================================================================
-- check_account_lockout reset failed_login_attempts to 0 as soon as a lock
-- expired, so the backoff (1 min, 5 min, 15 min, ...) never went past the
-- first step: 5 guesses per minute per account, about 7,200 a day.
--
-- The counter is now kept when a lock expires and restarts only after 24 h
-- without a failure (or on a successful login). The time of the last failure
-- is needed for that decay; last_failed_ip is not enough.
--
-- Idempotent.
-- =============================================================================

BEGIN;

ALTER TABLE users
    ADD COLUMN IF NOT EXISTS last_failed_login_at timestamptz;

COMMENT ON COLUMN users.last_failed_login_at IS
    'Time of the last failed password attempt; failed_login_attempts restarts after 24 h without a failure.';

COMMIT;
