-- =============================================================================
-- Migration 369: stalled-assignment notices sent once per period (P8-5e)
-- =============================================================================
-- The stalled-assignment check (escalation SLA job, every 2h, run by every
-- API instance) had no record of what it had already reported: supervisors
-- received the same notice at each run from each instance, indefinitely.
-- stalled_notified_at records the last notice; the job claims due rows
-- atomically (UPDATE ... RETURNING) and reminds at most once per
-- ESCALATION_STALLED_RENOTIFY_HOURS. A reassignment opens a new assignment
-- row, so the new holder's clock starts afresh.
--
-- Idempotent.
-- =============================================================================

BEGIN;

ALTER TABLE assignments ADD COLUMN IF NOT EXISTS stalled_notified_at TIMESTAMPTZ;

COMMENT ON COLUMN assignments.stalled_notified_at IS
    'Last stalled-assignment notice sent to the entity supervisors (NULL: never).';

COMMIT;
