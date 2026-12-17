-- ============================================================================
-- MIGRATION 338: Mandatory password change at next login
-- Date: 2026-12-16
--
-- Incident 2026-12-14: the `database-url` secret was stolen before rotation,
-- so every bcrypt hash in public.users must be treated as exfiltrated (weak
-- passwords are crackable offline). Every account that has a password must
-- change it at its next login, through the e-mail code flow
-- (/auth/password/change -> /auth/password/change/verify), so an attacker who
-- cracked a hash cannot complete the change without the mailbox.
--
-- Columns:
--   password_must_change  true = login only yields a restricted token whose
--                         sole use is the password change.
--   password_changed_at   set by every successful password change/reset.
--
-- Replay-safe: the data step only flags accounts created before the cutoff
-- whose password was never changed since, so re-running this file (legacy
-- replay mode) never re-flags someone who already changed it, and never flags
-- accounts created after the incident response.
-- Idempotent. Safe to re-run.
-- ============================================================================

BEGIN;

ALTER TABLE public.users
    ADD COLUMN IF NOT EXISTS password_must_change boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS password_changed_at timestamptz;

COMMENT ON COLUMN public.users.password_must_change IS
    'true: the next login only grants a restricted token usable for the e-mail-verified password change (incident 2026-12-14).';
COMMENT ON COLUMN public.users.password_changed_at IS
    'Last successful password change or reset (NULL = never changed since migration 338).';

UPDATE public.users
SET password_must_change = true
WHERE password_hash IS NOT NULL
  AND password_changed_at IS NULL
  AND created_at < TIMESTAMPTZ '2026-12-17 00:00:00+00'
  AND password_must_change = false;

COMMIT;
