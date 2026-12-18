-- ============================================================================
-- MIGRATION 346: licence payment fixes (phase L, steps L1 + L6 — 2026-12-18)
--
-- L1 — failed payments released their obligations NEVER:
--   A rejected / expired / failed / cancelled split left its obligations in
--   'payment_pending' with the dead payment_id: the licence could never be
--   paid again (16 obligations stuck on 3 expired bundle requests on
--   2026-12-18). The partial unique index idx_sr_commercial_license_unique
--   only freed the licence for PAID/EXPIRED requests, so a request whose
--   splits were all rejected blocked every new bundle request too.
--   Code: LicenseService.release_payment_obligations() now runs in the same
--   transaction as every terminal payment transition. This migration:
--     * releases the obligations already stuck (data fix, audited),
--     * frees the licence for every terminal request status,
--     * adds the 'payment_released' compliance event.
--
-- L6 — payment is not the licence:
--   Paying every obligation used to set the licence 'complete' and issue the
--   licence certificate although the ministries had not processed anything.
--   Now: 'paid' (every obligation settled → PAYMENT ATTESTATION, registry
--   QR with live ministry progress) then 'complete' (every obligation
--   processed by its ministry → licence certificate).
--     * commercial_licenses.status gains 'paid',
--     * attestation_number / attestation_url / attestation_generated_at,
--     * document_verifications doc_type gains 'payment_attestation',
--     * 'license_paid' compliance event,
--     * licences already 'complete' without every obligation processed are
--       moved back to 'paid' (none on 2026-12-18; kept for other envs).
--
-- Idempotent: safe to run twice.
-- ============================================================================

BEGIN;

-- ------------------------------------------------------------ L6: schema
ALTER TABLE commercial_licenses
    DROP CONSTRAINT IF EXISTS commercial_licenses_status_check;
ALTER TABLE commercial_licenses
    ADD CONSTRAINT commercial_licenses_status_check CHECK (status IN (
        'open', 'partial', 'paid', 'complete', 'overdue', 'suspended', 'closed'
    ));

ALTER TABLE commercial_licenses
    ADD COLUMN IF NOT EXISTS attestation_number varchar(40),
    ADD COLUMN IF NOT EXISTS attestation_url text,
    ADD COLUMN IF NOT EXISTS attestation_generated_at timestamptz;

COMMENT ON COLUMN commercial_licenses.attestation_number IS
    'Payment attestation number ATP-{year}-{registry code}: proves the payment, NOT the licence';

ALTER TABLE document_verifications
    DROP CONSTRAINT IF EXISTS document_verifications_doc_type_check;
ALTER TABLE document_verifications
    ADD CONSTRAINT document_verifications_doc_type_check CHECK (doc_type IN (
        'inspection_report', 'mise_en_demeure', 'seal', 'mission_report',
        'inspection_export', 'payment_attestation'
    ));

ALTER TABLE license_compliance_events
    DROP CONSTRAINT IF EXISTS license_compliance_events_event_type_check;
ALTER TABLE license_compliance_events
    ADD CONSTRAINT license_compliance_events_event_type_check CHECK (event_type IN (
        'license_created', 'obligation_created', 'payment_initiated',
        'payment_validated', 'obligation_routed', 'agent_approved',
        'agent_rejected', 'document_issued', 'obligation_completed',
        'overdue_flagged', 'penalty_applied', 'reminder_sent',
        'license_completed', 'license_renewed', 'license_suspended',
        'config_changed', 'waived',
        'license_paid', 'payment_released'
    ));

-- --------------------------------------- L1: in-flight = non-terminal only
DROP INDEX IF EXISTS idx_sr_commercial_license_unique;
CREATE UNIQUE INDEX idx_sr_commercial_license_unique
    ON service_requests (commercial_license_id)
    WHERE commercial_license_id IS NOT NULL
      AND status NOT IN ('PAID', 'EXPIRED', 'PAYMENT_FAILED', 'CANCELLED',
                         'REJECTED', 'COMPLETED');

-- ------------------------------------- L1: release obligations already stuck
-- payment_pending obligations whose payment can no longer complete.
DROP TABLE IF EXISTS _m346_released;
CREATE TEMP TABLE _m346_released (
    id uuid, license_id uuid, new_status varchar(20), payment_id uuid,
    fee_type varchar(20), amount numeric, payment_status text, payment_workflow text
) ON COMMIT DROP;

WITH dead AS (
    SELECT lo.id, lo.license_id, lo.payment_id, lo.fee_type, lo.amount,
           sp.status::text AS payment_status,
           sp.workflow_status::text AS payment_workflow
    FROM license_obligations lo
    JOIN service_payments sp ON sp.id = lo.payment_id
    WHERE lo.status = 'payment_pending'
      AND (sp.status::text IN ('failed', 'cancelled', 'refunded')
           OR sp.workflow_status::text IN ('rejected_by_agent', 'cancelled_by_user',
                                           'cancelled_by_agent', 'expired'))
), upd AS (
    UPDATE license_obligations lo
    SET status = CASE WHEN lo.due_date IS NOT NULL AND lo.due_date < CURRENT_DATE
                      THEN 'overdue' ELSE 'pending' END,
        payment_id = NULL,
        updated_at = NOW()
    FROM dead
    WHERE lo.id = dead.id
    RETURNING lo.id, lo.license_id, lo.status
)
INSERT INTO _m346_released
SELECT upd.id, upd.license_id, upd.status AS new_status, dead.payment_id,
       dead.fee_type, dead.amount, dead.payment_status, dead.payment_workflow
FROM upd JOIN dead ON dead.id = upd.id;

INSERT INTO license_compliance_events (license_id, obligation_id, event_type, event_data)
SELECT license_id, id, 'payment_released',
       jsonb_build_object(
           'payment_ids', jsonb_build_array(payment_id::text),
           'reason', 'migration_346_' || COALESCE(payment_workflow, payment_status),
           'new_status', new_status,
           'fee_type', fee_type,
           'amount', amount
       )
FROM _m346_released;

-- Bundle requests with no live split left: leave the in-flight state.
WITH req AS (
    SELECT sr.id,
           COUNT(*) FILTER (
               WHERE sp.status::text IN ('pending', 'processing')
                 AND sp.workflow_status::text NOT IN (
                     'rejected_by_agent', 'cancelled_by_user', 'cancelled_by_agent',
                     'expired', 'completed')
           ) AS live,
           COUNT(*) FILTER (WHERE sp.workflow_status::text = 'completed') AS done
    FROM service_requests sr
    JOIN service_payments sp ON sp.service_request_id = sr.id
    WHERE sr.workflow_code = 'BUNDLE_PAYMENT'
      AND sr.status IN ('SUBMITTED', 'PAYMENT_PENDING', 'PAYMENT_PROCESSING')
    GROUP BY sr.id
)
UPDATE service_requests sr
SET status = CASE WHEN req.done > 0 THEN 'PAID' ELSE 'PAYMENT_FAILED' END
        ::service_request_status_enum,
    updated_at = NOW()
FROM req
WHERE sr.id = req.id AND req.live = 0;

-- ---------------------------- counters + status of every touched licence
-- Same rules as LicenseService.update_license_counters (kept in sync):
-- complete = all active obligations completed/waived; paid = all settled.
DROP TABLE IF EXISTS _m346_recount;
CREATE TEMP TABLE _m346_recount ON COMMIT DROP AS
SELECT cl.id,
       cl.status AS old_status,
       c.paid, c.overdue, c.amount_paid, c.penalty_total,
       CASE
           WHEN cl.status IN ('suspended', 'closed') THEN cl.status
           WHEN c.active > 0 AND c.delivered >= c.active THEN 'complete'
           WHEN c.active > 0 AND c.settled >= c.active THEN 'paid'
           WHEN c.paid > 0 THEN 'partial'
           WHEN c.overdue > 0 THEN 'overdue'
           ELSE 'open'
       END AS new_status
FROM commercial_licenses cl
CROSS JOIN LATERAL (
    SELECT
        COUNT(*) FILTER (WHERE lo.status IN ('paid', 'processing', 'completed')) AS paid,
        COUNT(*) FILTER (WHERE lo.status IN ('paid', 'processing', 'completed', 'waived')) AS settled,
        COUNT(*) FILTER (WHERE lo.status IN ('completed', 'waived')) AS delivered,
        COUNT(*) FILTER (WHERE lo.status <> 'cancelled') AS active,
        COUNT(*) FILTER (WHERE lo.status = 'overdue') AS overdue,
        COALESCE(SUM(lo.amount) FILTER (
            WHERE lo.status IN ('paid', 'processing', 'completed')), 0) AS amount_paid,
        COALESCE(SUM(lo.penalty_amount), 0) AS penalty_total
    FROM license_obligations lo
    WHERE lo.license_id = cl.id
) c
WHERE cl.id IN (SELECT license_id FROM _m346_released)
   OR cl.status = 'complete';

UPDATE commercial_licenses cl
SET obligations_paid = r.paid,
    obligations_overdue = r.overdue,
    amount_paid = r.amount_paid,
    penalty_amount = r.penalty_total,
    status = r.new_status,
    completed_at = CASE WHEN r.new_status = 'complete' THEN cl.completed_at ELSE NULL END,
    updated_at = NOW()
FROM _m346_recount r
WHERE cl.id = r.id
  AND (cl.status IS DISTINCT FROM r.new_status
       OR cl.obligations_paid IS DISTINCT FROM r.paid
       OR cl.obligations_overdue IS DISTINCT FROM r.overdue
       OR cl.amount_paid IS DISTINCT FROM r.amount_paid
       OR cl.penalty_amount IS DISTINCT FROM r.penalty_total);

INSERT INTO license_compliance_events (license_id, event_type, event_data)
SELECT id,
       CASE new_status WHEN 'paid' THEN 'license_paid'
                       WHEN 'overdue' THEN 'overdue_flagged'
                       ELSE 'config_changed' END,
       jsonb_build_object('old_status', old_status, 'new_status', new_status,
                          'source', 'migration_346')
FROM _m346_recount
WHERE old_status IS DISTINCT FROM new_status;

COMMIT;
