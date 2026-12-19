-- =============================================================================
-- 350 — Field missions process (phase M2)
-- =============================================================================
-- 1. Inspection cancellation: cancelled_at/by/reason; the one-inspection-per
--    (agent, company, day) rule ignores cancelled rows so an inspection
--    opened by mistake can be cancelled and recreated the same day.
-- 2. Stale work: stale_flagged_at on inspections and missions (cleanup job
--    flags what it may not close by itself) + 2 rules.
-- 3. Mission completion forced by a supervisor: reason kept.
-- 4. Seal lift: seal_lifted_at/by/reason (status stays 'seal_approved';
--    seal_applied=false; the registry shows the seal as 'closed').
-- 5. Signature evidence: signature_hash / signature_signed_at columns
--    (the hash used to be appended to notes and was erased by complete()).
-- 6. E-mail template seal_lifted (owner); event type license_reactivated.
-- Idempotent: safe to run twice.
-- =============================================================================

BEGIN;

-- ------------------------------------------------------------ inspections
ALTER TABLE field_inspections
    ADD COLUMN IF NOT EXISTS cancelled_at timestamptz,
    ADD COLUMN IF NOT EXISTS cancelled_by uuid REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS cancellation_reason varchar(500),
    ADD COLUMN IF NOT EXISTS stale_flagged_at timestamptz,
    ADD COLUMN IF NOT EXISTS seal_lifted_at timestamptz,
    ADD COLUMN IF NOT EXISTS seal_lifted_by uuid REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS seal_lift_reason text,
    ADD COLUMN IF NOT EXISTS signature_hash varchar(64),
    ADD COLUMN IF NOT EXISTS signature_signed_at timestamptz;

-- Cancelled inspections no longer hold the (agent, company, day) slot.
-- The rule was a table constraint (full unique index): replaced by a
-- partial unique index of the same name. Second run: already partial, kept.
ALTER TABLE field_inspections
    DROP CONSTRAINT IF EXISTS uq_inspection_agent_company_day;
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_indexes
        WHERE indexname = 'uq_inspection_agent_company_day'
          AND indexdef NOT LIKE '%WHERE%'
    ) THEN
        DROP INDEX uq_inspection_agent_company_day;
    END IF;
END $$;
CREATE UNIQUE INDEX IF NOT EXISTS uq_inspection_agent_company_day
    ON field_inspections (agent_id, company_id, inspection_date)
    WHERE status <> 'cancelled';

-- Stale scan (cleanup job) and lifted seals per licence.
CREATE INDEX IF NOT EXISTS idx_fi_in_progress_date
    ON field_inspections (inspection_date)
    WHERE status = 'in_progress';
CREATE INDEX IF NOT EXISTS idx_fi_license_active_seal
    ON field_inspections (license_id)
    WHERE status = 'seal_approved' AND seal_lifted_at IS NULL;

-- Signature hash used to live in notes as "[SIG_HASH:<hash>:<iso ts>]".
UPDATE field_inspections
SET signature_hash = substring(notes FROM '\[SIG_HASH:([0-9a-f]+):'),
    signature_signed_at = NULLIF(
        substring(notes FROM '\[SIG_HASH:[0-9a-f]+:([^\]]+)\]'), '')::timestamptz
WHERE signature_hash IS NULL
  AND notes ~ '\[SIG_HASH:[0-9a-f]+:[^\]]+\]';

-- Seal lift logs 'license_reactivated' on the licence timeline.
ALTER TABLE license_compliance_events
    DROP CONSTRAINT IF EXISTS license_compliance_events_event_type_check;
ALTER TABLE license_compliance_events
    ADD CONSTRAINT license_compliance_events_event_type_check CHECK (event_type IN (
        'license_created', 'obligation_created', 'payment_initiated',
        'payment_validated', 'obligation_routed', 'agent_approved',
        'agent_rejected', 'document_issued', 'obligation_completed',
        'overdue_flagged', 'penalty_applied', 'reminder_sent',
        'license_completed', 'license_renewed', 'license_suspended',
        'config_changed', 'waived', 'license_paid', 'payment_released',
        'installment_plan_created', 'installment_paid', 'installment_overdue',
        'installment_plan_completed', 'installment_plan_defaulted',
        'installment_plan_cancelled',
        'license_reactivated'
    ));

-- --------------------------------------------------------------- missions
ALTER TABLE field_missions
    ADD COLUMN IF NOT EXISTS stale_flagged_at timestamptz,
    ADD COLUMN IF NOT EXISTS forced_completion_reason varchar(500);

CREATE INDEX IF NOT EXISTS idx_fm_in_progress_date
    ON field_missions (mission_date)
    WHERE status = 'in_progress';

-- ------------------------------------------------------------------ rules
INSERT INTO system_rules (
    rule_code, rule_category, name_es, name_fr, name_en,
    description, rule_value, value_type
)
SELECT 'FIELD_INSPECTION_STALE_DAYS', 'compliance',
       'Inspección abierta sin cerrar (días)',
       'Inspection ouverte non clôturée (jours)',
       'Open inspection not closed (days)',
       'Days after which an in-progress inspection is cancelled by the '
       'cleanup job when nothing was collected and no notice or seal exists; '
       'otherwise it is flagged to the supervisors.',
       '2', 'number'
WHERE NOT EXISTS (
    SELECT 1 FROM system_rules WHERE rule_code = 'FIELD_INSPECTION_STALE_DAYS'
);

INSERT INTO system_rules (
    rule_code, rule_category, name_es, name_fr, name_en,
    description, rule_value, value_type
)
SELECT 'FIELD_MISSION_STALE_GRACE_DAYS', 'compliance',
       'Misión en curso sin cerrar (días de gracia)',
       'Mission en cours non clôturée (jours de grâce)',
       'In-progress mission not closed (grace days)',
       'Days after the mission date before an in-progress mission is closed '
       'by the cleanup job (when no inspection is open and no field cash is '
       'pending) or flagged to its supervisor.',
       '1', 'number'
WHERE NOT EXISTS (
    SELECT 1 FROM system_rules WHERE rule_code = 'FIELD_MISSION_STALE_GRACE_DAYS'
);

-- ------------------------------------------------- seal lifted (owner)
INSERT INTO email_templates (
    template_code, name_es, name_fr, name_en,
    subject_es, subject_fr, subject_en,
    description_es, description_fr, description_en,
    variables, category, is_active, html_content
) VALUES (
    'seal_lifted',
    'Precinto levantado', 'Scellé levé', 'Seal lifted',
    'Precinto levantado - {{company_name}}',
    'Scellé levé - {{company_name}}',
    'Seal lifted - {{company_name}}',
    'Se levantó el precinto: la licencia vuelve a estar activa.',
    'Le scellé a été levé : la licence est de nouveau active.',
    'The seal was lifted: the licence is active again.',
    '["user_name", "company_name", "reason"]'::jsonb,
    'inspections', true,
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#15803d">Precinto levantado</h2>
<p>Estimado/a {{user_name}},</p>
<p>El precinto aplicado a <strong>{{company_name}}</strong> ha sido levantado. Su licencia comercial vuelve a estar activa.</p>
<p>Motivo: {{reason}}</p>
<p>Puede consultar el estado de su licencia en su espacio Facil.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
)
ON CONFLICT (template_code) DO NOTHING;

COMMIT;
