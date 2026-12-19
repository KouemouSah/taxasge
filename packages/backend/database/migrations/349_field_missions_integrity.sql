-- ============================================================================
-- MIGRATION 349: field missions — integrity & security (phase M, step M1
--                — 2026-12-18)
--
-- Decisions validated by the product owner (2026-12-18):
--   (1) no automatic seal approval: an unanswered proposal is ESCALATED
--       (seal_escalated_at), its status never changes without a human;
--   (2) an approved seal suspends the concerned licence only — the company
--       stays active (the previous licence status is kept for the lift, M2);
--   (5) several missions per site and day (one per team / zone).
--
-- Changes
--   field_missions        : drop UNIQUE (entity, site, date); template_id +
--                           UNIQUE (template_id, mission_date) keeps the
--                           daily template creation idempotent.
--   field_inspections     : med_settled_at / med_settled_payment_id (the
--                           company's payment settles the formal notice),
--                           seal_escalated_at, seal_license_previous_status.
--   service_payments      : client_request_key (Idempotency-Key stored in
--                           the DB, unique per collector) and at most ONE
--                           live field payment per inspection.
--   system_rules          : FIELD_SEAL_ESCALATION_HOURS (default 24).
--   backfill              : formal notices whose obligations are all paid
--                           are marked settled (same rule as the service).
--
-- Idempotent: safe to run twice.
-- ============================================================================

BEGIN;

-- ------------------------------------------------------------ missions
ALTER TABLE field_missions
    DROP CONSTRAINT IF EXISTS field_missions_entity_id_entity_location_id_mission_date_key;

ALTER TABLE field_missions
    ADD COLUMN IF NOT EXISTS template_id uuid
        REFERENCES mission_templates(id) ON DELETE SET NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_field_missions_template_date
    ON field_missions (template_id, mission_date)
    WHERE template_id IS NOT NULL;

COMMENT ON COLUMN field_missions.template_id IS
    'Template that created the mission (NULL = manual). Unique per date: the '
    'daily auto-creation never duplicates a template mission (migration 349).';

-- ----------------------------------------------------------- inspections
ALTER TABLE field_inspections
    ADD COLUMN IF NOT EXISTS med_settled_at timestamptz,
    ADD COLUMN IF NOT EXISTS med_settled_payment_id uuid,
    ADD COLUMN IF NOT EXISTS seal_escalated_at timestamptz,
    ADD COLUMN IF NOT EXISTS seal_license_previous_status varchar(20);

COMMENT ON COLUMN field_inspections.med_settled_at IS
    'Formal notice settled: every obligation it targets is paid (set by '
    'LicenseService.on_payment_completed). A settled notice never supports '
    'a seal for non-payment.';
COMMENT ON COLUMN field_inspections.seal_escalated_at IS
    'Seal proposal left unanswered past FIELD_SEAL_ESCALATION_HOURS: '
    'escalated to the main office and administrators. Never approves.';
COMMENT ON COLUMN field_inspections.seal_license_previous_status IS
    'Licence status before the seal suspended it (restored when the seal '
    'is lifted, phase M2).';

-- Pending proposals: escalation scan.
CREATE INDEX IF NOT EXISTS idx_fi_seal_escalation
    ON field_inspections (seal_proposed_at)
    WHERE status = 'seal_proposed' AND seal_escalated_at IS NULL;

-- -------------------------------------------------------- field payments
ALTER TABLE service_payments
    ADD COLUMN IF NOT EXISTS client_request_key varchar(128);

COMMENT ON COLUMN service_payments.client_request_key IS
    'Client Idempotency-Key of a field collection: a network retry returns '
    'the payment already created instead of charging twice (migration 349).';

CREATE UNIQUE INDEX IF NOT EXISTS uq_sp_field_client_key
    ON service_payments (collected_by, client_request_key)
    WHERE client_request_key IS NOT NULL;

-- Refuse to build the guard on top of existing duplicates.
DO $$
DECLARE dup integer;
BEGIN
    SELECT count(*) INTO dup FROM (
        SELECT field_inspection_id
        FROM service_payments
        WHERE collection_type = 'field'
          AND field_inspection_id IS NOT NULL
          AND workflow_status NOT IN (
              'rejected_by_agent', 'expired', 'cancelled_by_user', 'cancelled_by_agent')
        GROUP BY field_inspection_id
        HAVING count(*) > 1
    ) d;
    IF dup > 0 THEN
        RAISE EXCEPTION 'migration 349: % inspection(s) hold several live field payments — resolve them first', dup;
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_sp_field_inspection_live
    ON service_payments (field_inspection_id)
    WHERE collection_type = 'field'
      AND field_inspection_id IS NOT NULL
      AND workflow_status NOT IN (
          'rejected_by_agent', 'expired', 'cancelled_by_user', 'cancelled_by_agent');

-- ---------------------------------------------------------------- rules
INSERT INTO system_rules (
    rule_code, rule_category, name_es, name_fr, name_en,
    description, rule_value, value_type
)
SELECT 'FIELD_SEAL_ESCALATION_HOURS', 'compliance',
       'Escalado de precinto sin respuesta (horas)',
       'Escalade d''un scellé sans réponse (heures)',
       'Unanswered seal escalation (hours)',
       'Hours after a seal proposal before it is escalated to the main office '
       'and administrators. A seal is never approved automatically.',
       '24', 'number'
WHERE NOT EXISTS (
    SELECT 1 FROM system_rules WHERE rule_code = 'FIELD_SEAL_ESCALATION_HOURS'
);

-- ------------------------------------------- seal rejected (agent e-mail)
-- The rejection used to be silent: the proposing agent now gets an e-mail
-- and a push (event inspection.seal.rejected, push type SEAL_REJECTED).
INSERT INTO email_templates (
    template_code, name_es, name_fr, name_en,
    subject_es, subject_fr, subject_en,
    description_es, description_fr, description_en,
    variables, category, is_active, html_content
) VALUES (
    'seal_rejected',
    'Precinto rechazado', 'Scellé refusé', 'Seal rejected',
    'Propuesta de precinto rechazada - {{company_name}}',
    'Proposition de scellé refusée - {{company_name}}',
    'Seal proposal rejected - {{company_name}}',
    'El supervisor rechazó la propuesta de precinto del agente.',
    'Le superviseur a refusé la proposition de scellé de l''agent.',
    'The supervisor rejected the agent''s seal proposal.',
    '["user_name", "company_name", "reason"]'::jsonb,
    'inspections', true,
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Propuesta de precinto rechazada</h2>
<p>Estimado/a {{user_name}},</p>
<p>Su propuesta de precinto para <strong>{{company_name}}</strong> fue rechazada por el supervisor.</p>
<p>Motivo: {{reason}}</p>
<p>Consulte la inspección en la aplicación Inspector para continuar el seguimiento.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
)
ON CONFLICT (template_code) DO NOTHING;

-- ------------------------------------------------------------- backfill
-- Notices whose obligations are all paid: settled. Open notices close
-- (completed), a pending seal for non-payment is withdrawn — exactly what
-- InspectionService.settle_formal_notices does on each payment.
WITH cand AS (
    SELECT fi.id, fi.status, fi.seal_reason, fi.activity_conforme
    FROM field_inspections fi
    WHERE fi.mise_en_demeure_issued
      AND fi.med_settled_at IS NULL
      AND jsonb_typeof(fi.mise_en_demeure_obligations) = 'array'
      AND jsonb_array_length(fi.mise_en_demeure_obligations) > 0
      AND NOT EXISTS (
          SELECT 1 FROM license_obligations lo
          WHERE lo.id IN (
              SELECT e::uuid
              FROM jsonb_array_elements_text(fi.mise_en_demeure_obligations) e)
            AND lo.status NOT IN ('paid', 'processing', 'completed', 'waived')
      )
)
UPDATE field_inspections fi
SET med_settled_at = NOW(),
    status = CASE
        WHEN cand.status = 'mise_en_demeure' THEN 'completed'
        WHEN cand.status = 'seal_proposed'
             AND cand.seal_reason = 'non_paiement_apres_med' THEN 'seal_rejected'
        ELSE fi.status END,
    result = CASE
        WHEN cand.status = 'mise_en_demeure' THEN
            CASE WHEN cand.activity_conforme IS FALSE THEN 'non_conforme' ELSE 'conforme' END
        ELSE fi.result END,
    seal_applied = CASE
        WHEN cand.status = 'seal_proposed'
             AND cand.seal_reason = 'non_paiement_apres_med' THEN false
        ELSE fi.seal_applied END,
    seal_rejection_reason = CASE
        WHEN cand.status = 'seal_proposed'
             AND cand.seal_reason = 'non_paiement_apres_med'
        THEN 'Requerimiento saldado por el pago de la empresa'
        ELSE fi.seal_rejection_reason END,
    updated_at = NOW()
FROM cand
WHERE fi.id = cand.id;

-- seal_applied used to be set at the PROPOSAL: it now means "approved".
UPDATE field_inspections
SET seal_applied = (status = 'seal_approved'), updated_at = NOW()
WHERE seal_applied IS DISTINCT FROM (status = 'seal_approved');

COMMIT;
