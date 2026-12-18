-- ============================================================================
-- MIGRATION 345: shared counter queue for manual payments (phase D — 2026-12-18)
--
-- Before: a cash/check payment was PUSHED to one named agent at creation. The
-- citizen walks into the counter of their choice, so the agent present did not
-- see it (agents only saw assigned_agent_id = themselves); no lease, no
-- release, unassigned payments were never retried. The request's
-- entity_location_id is the processing entity's office (DGT, CNEDOGE…), not a
-- treasury counter, so it cannot carry the counter.
-- agent_workloads.current_assignments was never incremented (0 for every
-- agent while 13 had live assignments) and 6 payment_validation assignments
-- stayed 'assigned' on expired/validated payments.
--
-- After:
--   * service_payments carries its counter (treasury_location_id) and a
--     lease (claimed_by_agent_id + claim_expires_at), taken atomically by the
--     agent at the counter (payment_queue_service).
--   * agent_workloads.current_assignments is maintained by a trigger on
--     assignments (no more hand-written increments/decrements that drift).
--   * orphan payment_validation assignments are closed, counters recomputed.
-- ============================================================================

BEGIN;

-- ---------------------------------------------------------------- columns
ALTER TABLE service_payments
    ADD COLUMN IF NOT EXISTS treasury_location_id uuid
        REFERENCES entity_locations(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS claimed_by_agent_id uuid
        REFERENCES agent_profiles(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS claim_expires_at timestamptz;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'service_payments_claim_pair_check'
          AND conrelid = 'service_payments'::regclass
    ) THEN
        ALTER TABLE service_payments
            ADD CONSTRAINT service_payments_claim_pair_check
            CHECK ((claimed_by_agent_id IS NULL) = (claim_expires_at IS NULL));
    END IF;
END $$;

COMMENT ON COLUMN service_payments.treasury_location_id IS
    'Counter (entity_locations of the collecting entity) where the manual payment is expected. Filter of the shared queue, not an assignment.';
COMMENT ON COLUMN service_payments.claimed_by_agent_id IS
    'Agent holding the counter lease (payment_queue_service.claim). Valid only while claim_expires_at > now().';

CREATE INDEX IF NOT EXISTS idx_sp_counter_queue
    ON service_payments (entity_code, treasury_location_id, created_at, id)
    WHERE workflow_status IN ('pending_agent_review', 'escalated_supervisor');

CREATE INDEX IF NOT EXISTS idx_sp_claimed_by
    ON service_payments (claimed_by_agent_id)
    WHERE claimed_by_agent_id IS NOT NULL;

-- ------------------------------------------------ workload counter trigger
-- current_assignments must stay >= pending_declarations + in_progress_declarations
-- (constraint valid_pending_sum), hence the GREATEST.
CREATE OR REPLACE FUNCTION refresh_agent_current_assignments(p_profile uuid)
RETURNS void
LANGUAGE sql
AS $$
    UPDATE agent_workloads w
    SET current_assignments = GREATEST(
            (SELECT count(*) FROM assignments a
             WHERE a.agent_profile_id = p_profile
               AND a.status IN ('assigned', 'in_progress')),
            COALESCE(w.pending_declarations, 0) + COALESCE(w.in_progress_declarations, 0)
        ),
        last_updated_at = now()
    WHERE w.agent_profile_id = p_profile;
$$;

CREATE OR REPLACE FUNCTION trg_assignments_refresh_workload()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP IN ('UPDATE', 'DELETE') AND OLD.agent_profile_id IS NOT NULL THEN
        PERFORM refresh_agent_current_assignments(OLD.agent_profile_id);
    END IF;
    IF TG_OP IN ('INSERT', 'UPDATE') AND NEW.agent_profile_id IS NOT NULL
       AND (TG_OP = 'INSERT' OR NEW.agent_profile_id IS DISTINCT FROM OLD.agent_profile_id
            OR NEW.status IS DISTINCT FROM OLD.status) THEN
        PERFORM refresh_agent_current_assignments(NEW.agent_profile_id);
    END IF;
    RETURN NULL;
END;
$$;

DROP TRIGGER IF EXISTS trg_assignments_refresh_workload ON assignments;
CREATE TRIGGER trg_assignments_refresh_workload
    AFTER INSERT OR DELETE OR UPDATE OF status, agent_profile_id ON assignments
    FOR EACH ROW EXECUTE FUNCTION trg_assignments_refresh_workload();

-- ------------------------------------------------------------- data fixes
-- Orphan payment_validation assignments (payment no longer pending).
UPDATE assignments a
SET status = 'completed',
    completed_at = COALESCE(a.completed_at, sp.validated_at, now()),
    updated_at = now()
FROM service_payments sp
WHERE a.item_type = 'payment_validation'
  AND a.item_id = sp.id
  AND a.status IN ('assigned', 'in_progress')
  AND sp.workflow_status = 'completed';

UPDATE assignments a
SET status = 'cancelled',
    updated_at = now()
FROM service_payments sp
WHERE a.item_type = 'payment_validation'
  AND a.item_id = sp.id
  AND a.status IN ('assigned', 'in_progress')
  AND sp.workflow_status IN ('expired', 'cancelled_by_user', 'cancelled_by_agent', 'rejected_by_agent');

-- Full recompute (also fixes rows the trigger did not touch).
UPDATE agent_workloads w
SET current_assignments = GREATEST(
        (SELECT count(*) FROM assignments a
         WHERE a.agent_profile_id = w.agent_profile_id
           AND a.status IN ('assigned', 'in_progress')),
        COALESCE(w.pending_declarations, 0) + COALESCE(w.in_progress_declarations, 0)
    ),
    last_updated_at = now();

-- Counter of payments still waiting: the assigned agent's counter.
UPDATE service_payments sp
SET treasury_location_id = ap.entity_location_id
FROM agent_profiles ap
WHERE sp.assigned_agent_id = ap.id
  AND sp.treasury_location_id IS NULL
  AND ap.entity_location_id IS NOT NULL
  AND sp.workflow_status IN ('pending_agent_review', 'escalated_supervisor');

COMMIT;
