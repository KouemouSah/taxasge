-- ============================================================================
-- MIGRATION 348: licence instalment plans — notification templates
--                (phase L, step L4 — 2026-12-18)
--
-- The daily job `licence-installments` (migration 347) used to reuse the
-- obligation_reminder / OBLIGATION_OVERDUE templates with a free-text message.
-- Instalments now have their own events (app/core/events/event_types.py):
--     installment.reminder         → installment_reminder
--     installment.overdue          → installment_overdue
--     installment.plan_defaulted   → installment_plan_defaulted
-- Each event is sent by e-mail, SMS and push (notification_handler.py).
--
-- Variables (filled by LicencePaymentService._notification_payload):
--   user_name, company_name, fiscal_year, installment_seq, installments_count,
--   total_amount (formatted XAF), due_date (DD/MM/YYYY), plan_amount_paid,
--   plan_remaining, company_url.
--
-- SMS bodies are GSM-7 (no accents) to stay within 2 segments.
-- ON CONFLICT DO NOTHING: templates edited by an administrator are kept.
-- Idempotent: safe to run twice. Requires 347.
-- ============================================================================

BEGIN;

-- ------------------------------------------------------------------ e-mail
INSERT INTO email_templates (
    template_code, name_es, name_fr, name_en,
    subject_es, subject_fr, subject_en,
    description_es, description_fr, description_en,
    variables, category, is_active, html_content
) VALUES
(
    'installment_reminder',
    'Recordatorio de cuota', 'Rappel d''échéance', 'Instalment reminder',
    'Cuota {{installment_seq}}/{{installments_count}} - {{company_name}}',
    'Échéance {{installment_seq}}/{{installments_count}} - {{company_name}}',
    'Tranche {{installment_seq}}/{{installments_count}} - {{company_name}}',
    'Cuota de un plan de pago de licencia que vence en los próximos días.',
    'Échéance d''un plan de paiement de licence arrivant à terme dans les prochains jours.',
    'Licence payment-plan tranche falling due in the next days.',
    '["user_name", "company_name", "fiscal_year", "installment_seq", "installments_count", "total_amount", "due_date", "plan_remaining", "company_url"]'::jsonb,
    'fiscal_alerts', true,
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Recordatorio de cuota</h2>
<p>Estimado/a {{user_name}},</p>
<p>La cuota <strong>{{installment_seq}}/{{installments_count}}</strong> del plan de pago de la licencia {{fiscal_year}} de <strong>{{company_name}}</strong> vence el <strong>{{due_date}}</strong>.</p>
<p>Importe: <strong>{{total_amount}} XAF</strong> &middot; Saldo del plan: {{plan_remaining}} XAF</p>
<p>Pague con Mobile Money o en la ventanilla del Tesoro con el comprobante QR.</p>
<p style="margin-top:20px"><a href="{{company_url}}" style="background:#1d4ed8;color:#ffffff;padding:10px 20px;border-radius:4px;text-decoration:none">Pagar la cuota</a></p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'installment_overdue',
    'Cuota vencida', 'Échéance en retard', 'Overdue instalment',
    'Cuota vencida {{installment_seq}}/{{installments_count}} - {{company_name}}',
    'Échéance en retard {{installment_seq}}/{{installments_count}} - {{company_name}}',
    'Overdue tranche {{installment_seq}}/{{installments_count}} - {{company_name}}',
    'Cuota no pagada en su fecha: el plan se incumple al final del periodo de gracia.',
    'Échéance impayée à sa date : le plan devient défaillant à la fin du délai de grâce.',
    'Unpaid tranche: the plan defaults at the end of the grace period.',
    '["user_name", "company_name", "fiscal_year", "installment_seq", "installments_count", "total_amount", "due_date", "plan_remaining", "company_url"]'::jsonb,
    'fiscal_alerts', true,
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b91c1c">Cuota vencida</h2>
<p>Estimado/a {{user_name}},</p>
<p>La cuota <strong>{{installment_seq}}/{{installments_count}}</strong> ({{total_amount}} XAF) del plan de pago de la licencia {{fiscal_year}} de <strong>{{company_name}}</strong> venció el <strong>{{due_date}}</strong> sin ser pagada.</p>
<p>Regularice cuanto antes: al final del periodo de gracia el plan se considera incumplido y el saldo ({{plan_remaining}} XAF) pasa a ser exigible de inmediato, con las penalizaciones aplicables.</p>
<p style="margin-top:20px"><a href="{{company_url}}" style="background:#b91c1c;color:#ffffff;padding:10px 20px;border-radius:4px;text-decoration:none">Regularizar ahora</a></p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'installment_plan_defaulted',
    'Plan de pago incumplido', 'Plan de paiement défaillant', 'Payment plan defaulted',
    'Plan de pago incumplido - {{company_name}}',
    'Plan de paiement défaillant - {{company_name}}',
    'Payment plan defaulted - {{company_name}}',
    'El periodo de gracia terminó: el saldo del plan es exigible en una sola vez.',
    'Le délai de grâce est écoulé : le reste du plan est dû en une fois.',
    'The grace period ended: the plan balance is due at once.',
    '["user_name", "company_name", "fiscal_year", "installments_count", "total_amount", "plan_amount_paid", "plan_remaining", "company_url"]'::jsonb,
    'fiscal_alerts', true,
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b91c1c">Plan de pago incumplido</h2>
<p>Estimado/a {{user_name}},</p>
<p>El plan de pago a plazos de la licencia {{fiscal_year}} de <strong>{{company_name}}</strong> ha sido declarado incumplido al no regularizarse una cuota vencida.</p>
<p>Pagado: {{plan_amount_paid}} XAF &middot; Saldo exigible de inmediato: <strong>{{plan_remaining}} XAF</strong>. Las cuotas restantes quedan anuladas y se aplican las penalizaciones por retraso.</p>
<p style="margin-top:20px"><a href="{{company_url}}" style="background:#b91c1c;color:#ffffff;padding:10px 20px;border-radius:4px;text-decoration:none">Pagar el saldo</a></p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
)
ON CONFLICT (template_code) DO NOTHING;

-- --------------------------------------------------------------------- SMS
INSERT INTO sms_templates (
    template_code, name_es, name_fr, name_en,
    content_es, content_fr, content_en,
    variables, category, max_segments, is_active
) VALUES
(
    'INSTALLMENT_REMINDER',
    'Recordatorio de cuota', 'Rappel d''échéance', 'Instalment reminder',
    'FACIL: cuota {{installment_seq}}/{{installments_count}} de {{company_name}} ({{total_amount}} XAF) vence el {{due_date}}. Pague en facil.gq',
    'FACIL: echeance {{installment_seq}}/{{installments_count}} de {{company_name}} ({{total_amount}} XAF) due le {{due_date}}. Payez sur facil.gq',
    'FACIL: tranche {{installment_seq}}/{{installments_count}} of {{company_name}} ({{total_amount}} XAF) due on {{due_date}}. Pay at facil.gq',
    '["company_name", "installment_seq", "installments_count", "total_amount", "due_date"]'::jsonb,
    'fiscal_alerts', 2, true
),
(
    'INSTALLMENT_OVERDUE',
    'Cuota vencida', 'Échéance en retard', 'Overdue instalment',
    'FACIL: cuota {{installment_seq}}/{{installments_count}} de {{company_name}} ({{total_amount}} XAF) vencida el {{due_date}}. Regularice en facil.gq para evitar el incumplimiento.',
    'FACIL: echeance {{installment_seq}}/{{installments_count}} de {{company_name}} ({{total_amount}} XAF) impayee depuis le {{due_date}}. Regularisez sur facil.gq.',
    'FACIL: tranche {{installment_seq}}/{{installments_count}} of {{company_name}} ({{total_amount}} XAF) overdue since {{due_date}}. Pay at facil.gq to avoid default.',
    '["company_name", "installment_seq", "installments_count", "total_amount", "due_date"]'::jsonb,
    'fiscal_alerts', 2, true
),
(
    'INSTALLMENT_PLAN_DEFAULTED',
    'Plan de pago incumplido', 'Plan de paiement défaillant', 'Payment plan defaulted',
    'FACIL: plan de pago de {{company_name}} incumplido. Saldo exigible: {{plan_remaining}} XAF. Pague en facil.gq',
    'FACIL: plan de paiement de {{company_name}} defaillant. Reste du: {{plan_remaining}} XAF. Payez sur facil.gq',
    'FACIL: payment plan of {{company_name}} defaulted. Balance due: {{plan_remaining}} XAF. Pay at facil.gq',
    '["company_name", "plan_remaining"]'::jsonb,
    'fiscal_alerts', 2, true
)
ON CONFLICT (template_code) DO NOTHING;

COMMIT;
