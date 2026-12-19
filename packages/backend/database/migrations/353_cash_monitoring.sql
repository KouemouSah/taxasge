-- =============================================================================
-- Migration 353 — Cash module monitoring (phase E5)
-- =============================================================================
-- Hourly cash monitoring job (core/scheduler `cash-monitoring`):
--   * late remittance: a non-historical session still open/closed past the
--     block threshold (CASH_MAX_UNREMITTED_HOURS_COUNTER / _FIELD) notifies
--     the agent + the site supervisors ONCE PER SESSION PER DAY
--     (cash_sessions.late_notified_on, set atomically by the job);
--   * discrepancy escalation: a session still in `discrepancy` N hours after
--     the first variance (cash_sessions.escalated_at, set by the count) is
--     escalated ONCE to the entity main office + admins
--     (cash_sessions.discrepancy_escalated_at);
--   * stale empty sessions: an open session with no ledger line and no
--     opening float, older than N hours, is cancelled (it would otherwise
--     block its agent with no cash at stake).
-- Replaces the field cash SLA checks of field_sla_service (FIELD_CASH_SLA_*),
-- which read field_collected payments outside the session model.
-- Idempotent.
-- =============================================================================

BEGIN;

ALTER TABLE cash_sessions
    ADD COLUMN IF NOT EXISTS late_notified_on          date,
    ADD COLUMN IF NOT EXISTS discrepancy_escalated_at  timestamptz;

COMMENT ON COLUMN cash_sessions.late_notified_on IS
    'Last day a late-remittance notification was sent (one per session per day). Phase E5.';
COMMENT ON COLUMN cash_sessions.discrepancy_escalated_at IS
    'When an unresolved discrepancy was escalated by the monitoring job (once). Phase E5.';

INSERT INTO system_rules (rule_code, rule_category, name_es, name_fr, name_en,
                          description, rule_value, value_type)
SELECT v.code, 'compliance', v.es, v.fr, v.en, v.descr, v.val::jsonb, v.vtype
FROM (VALUES
    ('CASH_DISCREPANCY_ESCALATION_HOURS',
     'Escalado de diferencia de caja no resuelta (horas)',
     'Escalade d''un écart de caisse non résolu (heures)',
     'Unresolved cash discrepancy escalation (hours)',
     'A session still in discrepancy this long after the first variance is escalated once.',
     '24', 'number'),
    ('CASH_STALE_EMPTY_SESSION_HOURS',
     'Anulación de caja vacía abandonada (horas)',
     'Annulation d''une caisse vide abandonnée (heures)',
     'Stale empty cash session cancellation (hours)',
     'An open session without any collection nor opening float is cancelled after this delay.',
     '24', 'number')
) AS v(code, es, fr, en, descr, val, vtype)
WHERE NOT EXISTS (SELECT 1 FROM system_rules s WHERE s.rule_code = v.code);

-- Retired by phase E5: field cash is monitored through cash sessions.
UPDATE system_rules SET is_active = false, updated_at = NOW()
WHERE rule_code IN ('FIELD_CASH_SLA_WARNING_HOURS', 'FIELD_CASH_SLA_ESCALATION_DAYS')
  AND is_active = true;

COMMIT;
