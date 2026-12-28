-- =============================================================================
-- Migration 368: one open assignment per item (P8-5a)
-- =============================================================================
-- Nothing in the schema prevented two open assignments (assigned, in_progress,
-- pending_review) for the same item: integrity relied on application locks
-- only. Duplicates left behind by the legacy paths are closed first, keeping
-- the row of the agent who holds the service request (assigned_to), else the
-- most recent; then a partial unique index makes a second open assignment
-- impossible for every item type (service requests, obligations, payments).
--
-- Idempotent: re-running closes nothing more and the index already exists.
-- =============================================================================

BEGIN;

WITH ranked AS (
    SELECT a.id,
           row_number() OVER (
               PARTITION BY a.item_type, a.item_id
               ORDER BY (a.item_type = 'service_request' AND ap.user_id = sr.assigned_to) DESC NULLS LAST,
                        a.assigned_at DESC NULLS LAST, a.created_at DESC NULLS LAST, a.id DESC
           ) AS rn
    FROM assignments a
    LEFT JOIN agent_profiles ap ON ap.id = a.agent_profile_id
    LEFT JOIN service_requests sr ON a.item_type = 'service_request' AND sr.id = a.item_id
    WHERE a.status IN ('assigned', 'in_progress', 'pending_review')
)
UPDATE assignments a
SET status = 'cancelled',
    notes = concat_ws(' | ', NULLIF(a.notes, ''), 'closed by migration 368: duplicate open assignment'),
    updated_at = NOW()
FROM ranked r
WHERE a.id = r.id AND r.rn > 1;

CREATE UNIQUE INDEX IF NOT EXISTS uq_assignments_open_item
    ON assignments (item_type, item_id)
    WHERE status IN ('assigned', 'in_progress', 'pending_review');

COMMENT ON INDEX uq_assignments_open_item IS
    'P8-5a: at most one open assignment (assigned, in_progress, pending_review) per item';

COMMIT;
