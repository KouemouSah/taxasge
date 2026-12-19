-- ============================================================================
-- MIGRATION 352: Cash remittance, count and booking (phase E3) + arqueo and
-- cash journal (phase E4). Plan PAYMENTS_SCOPE_VERIFICATION_2026-12-17.
--
-- Builds on 351 (cash_sessions / cash_session_payments / cash_counts).
--
--   cash_sessions : cash and cheque variances kept apart (decision 4),
--                   discrepancy resolution (justification, resolver),
--                   escalation timestamp, and a BOOKED session is frozen
--                   (trigger) — corrections are reversal lines in the
--                   agent's current session, never edits of a booked one.
--   cash_counts   : cheque variance of each count (recounts are new rows).
--   export_type_enum : 'cash_journal' (daily cash journal per site).
--   Notifications : e-mail templates cash_session_remitted,
--                   cash_variance_detected, cash_session_booked,
--                   cash_remittance_late; SMS CASH_VARIANCE / CASH_LATE.
--
-- Count rule: expected cash = opening float + cash collected (net of
-- reversals); expected cheques = cheques collected. |variance| <= tolerance
-- on both (and same cheque count) → booked at once; otherwise the session
-- goes to 'discrepancy' (recount = new count row, or resolution with a
-- justification by another supervisor than the last counter).
-- Idempotent: safe to run twice.
-- ============================================================================

-- ALTER TYPE ... ADD VALUE: allowed in a transaction (PG 12+), the new value
-- is only used by application code after commit.
ALTER TYPE export_type_enum ADD VALUE IF NOT EXISTS 'cash_journal';

BEGIN;

ALTER TABLE cash_sessions
    ADD COLUMN IF NOT EXISTS variance_cash            numeric(18,2),
    ADD COLUMN IF NOT EXISTS variance_check           numeric(18,2),
    ADD COLUMN IF NOT EXISTS counted_check_count      integer,
    ADD COLUMN IF NOT EXISTS declared_check_count     integer,
    ADD COLUMN IF NOT EXISTS resolution_justification text,
    ADD COLUMN IF NOT EXISTS resolved_by              uuid REFERENCES users(id),
    ADD COLUMN IF NOT EXISTS resolved_at              timestamptz,
    ADD COLUMN IF NOT EXISTS escalated_at             timestamptz;

ALTER TABLE cash_counts
    ADD COLUMN IF NOT EXISTS variance_check numeric(18,2);

-- Remittance queue (supervisor) by site and state.
CREATE INDEX IF NOT EXISTS idx_cash_sessions_queue
    ON cash_sessions (entity_code, status, remitted_at, id)
    WHERE status IN ('closed', 'remitted', 'discrepancy');

-- A booked drawer is final: no column may change any more.
CREATE OR REPLACE FUNCTION cash_sessions_booked_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status = 'booked'
       AND (to_jsonb(NEW) - 'updated_at') IS DISTINCT FROM (to_jsonb(OLD) - 'updated_at') THEN
        RAISE EXCEPTION 'cash session % is booked and cannot change', OLD.session_number
            USING ERRCODE = 'check_violation';
    END IF;
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'cash sessions are never deleted' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_cash_sessions_booked_immutable ON cash_sessions;
CREATE TRIGGER trg_cash_sessions_booked_immutable
    BEFORE UPDATE ON cash_sessions
    FOR EACH ROW EXECUTE FUNCTION cash_sessions_booked_immutable();

DROP TRIGGER IF EXISTS trg_cash_sessions_no_delete ON cash_sessions;
CREATE TRIGGER trg_cash_sessions_no_delete
    BEFORE DELETE ON cash_sessions
    FOR EACH ROW EXECUTE FUNCTION cash_sessions_booked_immutable();

-- Counts are evidence: append-only.
CREATE OR REPLACE FUNCTION cash_counts_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'cash_counts is append-only (a recount is a new row)'
        USING ERRCODE = 'check_violation';
END $$;

DROP TRIGGER IF EXISTS trg_cash_counts_immutable ON cash_counts;
CREATE TRIGGER trg_cash_counts_immutable
    BEFORE UPDATE OR DELETE ON cash_counts
    FOR EACH ROW EXECUTE FUNCTION cash_counts_immutable();

-- Export file prefix for the cash journal.
CREATE OR REPLACE FUNCTION public.generate_export_filename(
    p_export_type export_type_enum, p_period_start date, p_period_end date,
    p_format character varying)
 RETURNS character varying
 LANGUAGE plpgsql
AS $function$
DECLARE
    v_prefix VARCHAR;
    v_timestamp VARCHAR;
BEGIN
    v_prefix := CASE p_export_type::text
        WHEN 'sage_x3' THEN 'SAGE_TRS'
        WHEN 'ministry_report' THEN 'RPT_MIN'
        WHEN 'bank_central' THEN 'BEAC'
        WHEN 'audit_report' THEN 'AUDIT'
        WHEN 'reconciliation' THEN 'RECON'
        WHEN 'cash_journal' THEN 'CAJA'
        ELSE 'EXPORT'
    END;

    v_timestamp := TO_CHAR(NOW(), 'YYYYMMDD_HH24MI');

    RETURN v_prefix || '_' ||
           TO_CHAR(p_period_start, 'YYYYMMDD') || '_' ||
           TO_CHAR(p_period_end, 'YYYYMMDD') || '_' ||
           v_timestamp || '.' || p_format;
END;
$function$;

-- ------------------------------------------------------------ e-mail
INSERT INTO email_templates (
    template_code, name_es, name_fr, name_en,
    subject_es, subject_fr, subject_en,
    description_es, description_fr, description_en,
    variables, category, is_active, html_content
)
SELECT v.code, v.n_es, v.n_fr, v.n_en, v.s_es, v.s_fr, v.s_en,
       v.d_es, v.d_fr, v.d_en, v.vars::jsonb, 'treasury', true, v.html
FROM (VALUES
(
    'cash_session_remitted',
    'Remesa de caja recibida', 'Remise de caisse reçue', 'Cash remittance received',
    'Remesa de caja {{session_number}} por contar', 'Remise de caisse {{session_number}} à compter',
    'Cash remittance {{session_number}} to count',
    'Un agente entregó su caja: debe contarse.', 'Un agent a remis sa caisse : elle doit être comptée.',
    'An agent handed over their cash: it must be counted.',
    '["user_name", "session_number", "agent_name", "site_name", "expected_total", "payments_count"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Remesa de caja por contar</h2>
<p>Estimado/a {{user_name}},</p>
<p>{{agent_name}} entregó la caja <strong>{{session_number}}</strong> ({{site_name}}): {{payments_count}} cobros, total esperado {{expected_total}} XAF.</p>
<p>Cuente el efectivo en el módulo Caja de Facil. La caja no se contabiliza hasta su recuento.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'cash_variance_detected',
    'Diferencia de caja', 'Écart de caisse', 'Cash variance',
    'Diferencia en la caja {{session_number}}', 'Écart sur la caisse {{session_number}}',
    'Variance on cash session {{session_number}}',
    'El recuento de una caja no coincide con lo esperado.', 'Le comptage d''une caisse ne correspond pas au montant attendu.',
    'The count of a cash session does not match the expected amount.',
    '["user_name", "session_number", "agent_name", "site_name", "expected_total", "counted_total", "variance"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b91c1c">Diferencia de caja</h2>
<p>Estimado/a {{user_name}},</p>
<p>El recuento de la caja <strong>{{session_number}}</strong> de {{agent_name}} ({{site_name}}) no coincide.</p>
<p>Esperado: {{expected_total}} XAF — Contado: {{counted_total}} XAF — Diferencia: <strong>{{variance}} XAF</strong>.</p>
<p>La caja queda bloqueada hasta un nuevo recuento o una resolución justificada.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'cash_session_booked',
    'Caja contabilizada', 'Caisse comptabilisée', 'Cash session booked',
    'Caja {{session_number}} contabilizada', 'Caisse {{session_number}} comptabilisée',
    'Cash session {{session_number}} booked',
    'La caja fue contada y contabilizada.', 'La caisse a été comptée et comptabilisée.',
    'The cash session was counted and booked.',
    '["user_name", "session_number", "site_name", "counted_total", "variance"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#15803d">Caja contabilizada</h2>
<p>Estimado/a {{user_name}},</p>
<p>Su caja <strong>{{session_number}}</strong> ({{site_name}}) fue contada y contabilizada: {{counted_total}} XAF, diferencia {{variance}} XAF.</p>
<p>El acta de arqueo está disponible en el módulo Caja de Facil.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'cash_remittance_late',
    'Remesa de caja atrasada', 'Remise de caisse en retard', 'Late cash remittance',
    'Caja {{session_number}} sin remitir', 'Caisse {{session_number}} non remise',
    'Cash session {{session_number}} not handed over',
    'Una caja no fue entregada en el plazo.', 'Une caisse n''a pas été remise dans le délai.',
    'A cash session was not handed over in time.',
    '["user_name", "session_number", "agent_name", "site_name", "expected_total", "hours_late"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Remesa de caja atrasada</h2>
<p>Estimado/a {{user_name}},</p>
<p>La caja <strong>{{session_number}}</strong> de {{agent_name}} ({{site_name}}) no fue entregada desde hace {{hours_late}} horas. Total en poder del agente: {{expected_total}} XAF.</p>
<p>El agente no puede cobrar en efectivo hasta la remesa o un desbloqueo del supervisor.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
)
) AS v(code, n_es, n_fr, n_en, s_es, s_fr, s_en, d_es, d_fr, d_en, vars, html)
WHERE NOT EXISTS (SELECT 1 FROM email_templates t WHERE t.template_code = v.code);

-- ------------------------------------------------------------ SMS
INSERT INTO sms_templates (
    template_code, name_es, name_fr, name_en,
    content_es, content_fr, content_en,
    variables, category, max_segments, is_active
)
SELECT v.code, v.n_es, v.n_fr, v.n_en, v.c_es, v.c_fr, v.c_en, v.vars::jsonb,
       'treasury', 2, true
FROM (VALUES
(
    'CASH_VARIANCE',
    'Diferencia de caja', 'Ecart de caisse', 'Cash variance',
    'FACIL: diferencia de {{variance}} XAF en la caja {{session_number}}. Caja bloqueada hasta recuento.',
    'FACIL: ecart de {{variance}} XAF sur la caisse {{session_number}}. Caisse bloquee jusqu''au recomptage.',
    'FACIL: variance of {{variance}} XAF on cash session {{session_number}}. Blocked until recount.',
    '["variance", "session_number"]'
),
(
    'CASH_LATE',
    'Remesa atrasada', 'Remise en retard', 'Late remittance',
    'FACIL: la caja {{session_number}} no fue entregada ({{hours_late}} h). Entreguela a su supervisor.',
    'FACIL: la caisse {{session_number}} n''est pas remise ({{hours_late}} h). Remettez-la a votre superviseur.',
    'FACIL: cash session {{session_number}} not handed over ({{hours_late}} h). Hand it to your supervisor.',
    '["session_number", "hours_late"]'
)
) AS v(code, n_es, n_fr, n_en, c_es, c_fr, c_en, vars)
WHERE NOT EXISTS (SELECT 1 FROM sms_templates t WHERE t.template_code = v.code);

COMMIT;
