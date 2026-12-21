-- =============================================================================
-- 360 — E-mail bodies per language (fr / en) + field mission templates
-- =============================================================================
-- Idempotent (safe to run twice).
--
-- email_templates already stores name / subject / description per language
-- but a single body (html_content, Spanish). The notification handler now
-- renders html_content_<lang> when present and falls back to html_content
-- (Spanish, official language) otherwise, so templates can be translated one
-- by one without breaking any sender.
--
-- This migration translates the 7 field-control templates (M4/M6). Bodies are
-- only written while the column is still empty: a later edit by an
-- administrator is never overwritten.
-- =============================================================================

BEGIN;

ALTER TABLE email_templates ADD COLUMN IF NOT EXISTS html_content_fr TEXT;
ALTER TABLE email_templates ADD COLUMN IF NOT EXISTS html_content_en TEXT;

COMMENT ON COLUMN email_templates.html_content IS
    'E-mail body in Spanish (default and fallback for every language).';
COMMENT ON COLUMN email_templates.html_content_fr IS
    'E-mail body in French; NULL = fall back to html_content (Spanish).';
COMMENT ON COLUMN email_templates.html_content_en IS
    'E-mail body in English; NULL = fall back to html_content (Spanish).';

UPDATE email_templates t
SET html_content_fr = COALESCE(t.html_content_fr, v.fr),
    html_content_en = COALESCE(t.html_content_en, v.en),
    updated_at = NOW()
FROM (VALUES
(
    'mission_agent_assigned',
    $fr$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Nouvelle mission terrain</h2>
<p>Bonjour {{agent_name}},</p>
<p>Vous avez été affecté(e) à la mission <strong>{{mission_title}}</strong> du <strong>{{mission_date}}</strong>.</p>
<p>Zones : {{zone_names}}<br>Objectif : {{target_inspections}} contrôles<br>Superviseur : {{supervisor_name}}</p>
<p>Consultez votre itinéraire dans l'application Inspecteur.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Ce message est automatique. Merci de ne pas y répondre.</p>
</div>$fr$,
    $en$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">New field mission</h2>
<p>Dear {{agent_name}},</p>
<p>You have been assigned to the mission <strong>{{mission_title}}</strong> on <strong>{{mission_date}}</strong>.</p>
<p>Zones: {{zone_names}}<br>Target: {{target_inspections}} inspections<br>Supervisor: {{supervisor_name}}</p>
<p>Check your itinerary in the Inspector app.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automatic message. Please do not reply.</p>
</div>$en$
),
(
    'mission_started',
    $fr$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>La mission <strong>{{mission_title}}</strong> du {{mission_date}} est en cours. Zones : {{zone_names}}. Objectif : {{target_inspections}} contrôles.</p>
</div>$fr$,
    $en$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>The mission <strong>{{mission_title}}</strong> of {{mission_date}} is under way. Zones: {{zone_names}}. Target: {{target_inspections}} inspections.</p>
</div>$en$
),
(
    'mission_completed_summary',
    $fr$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Mission terminée</h2>
<p>Bonjour {{supervisor_name}},</p>
<p>La mission <strong>{{mission_title}}</strong> du {{mission_date}} a été clôturée.</p>
<ul>
<li>Contrôles : {{actual_inspections}} / {{target_inspections}} ({{agent_count}} agents)</li>
<li>Conformes : {{conforme_count}} · Non conformes : {{non_conforme_count}}</li>
<li>Objectifs visités : {{targets_visited}} · Non visités (replanifiés) : {{targets_missed}}</li>
<li>Encaissé en espèces : {{collected_amount}} XAF</li>
<li>Contrôles hors site à examiner : {{off_site_count}}</li>
</ul>
<p><a href="{{site_url}}/dashboard/supervisor/inspections/missions/{{mission_id}}">Voir la mission, ses statistiques et le rapport PDF</a></p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Ce message est automatique. Merci de ne pas y répondre.</p>
</div>$fr$,
    $en$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Mission completed</h2>
<p>Dear {{supervisor_name}},</p>
<p>The mission <strong>{{mission_title}}</strong> of {{mission_date}} has been closed.</p>
<ul>
<li>Inspections: {{actual_inspections}} / {{target_inspections}} ({{agent_count}} agents)</li>
<li>Compliant: {{conforme_count}} · Non-compliant: {{non_conforme_count}}</li>
<li>Targets visited: {{targets_visited}} · Not visited (rescheduled): {{targets_missed}}</li>
<li>Collected in cash: {{collected_amount}} XAF</li>
<li>Off-site inspections to review: {{off_site_count}}</li>
</ul>
<p><a href="{{site_url}}/dashboard/supervisor/inspections/missions/{{mission_id}}">View the mission, its statistics and the PDF report</a></p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automatic message. Please do not reply.</p>
</div>$en$
),
(
    'mission_cancelled',
    $fr$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Bonjour {{agent_name}},</p>
<p>La mission <strong>{{mission_title}}</strong> du {{mission_date}} a été annulée. {{cancellation_reason}}</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Ce message est automatique. Merci de ne pas y répondre.</p>
</div>$fr$,
    $en$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Dear {{agent_name}},</p>
<p>The mission <strong>{{mission_title}}</strong> of {{mission_date}} has been cancelled. {{cancellation_reason}}</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automatic message. Please do not reply.</p>
</div>$en$
),
(
    'mission_daily_reminder',
    $fr$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Rappel : mission {{mission_title}} le {{mission_date}}. Zones : {{zone_names}}. Objectif : {{target_inspections}} contrôles.</p>
</div>$fr$,
    $en$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Reminder: mission {{mission_title}} on {{mission_date}}. Zones: {{zone_names}}. Target: {{target_inspections}} inspections.</p>
</div>$en$
),
(
    'field_plan_draft_ready',
    $fr$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Plan hebdomadaire à valider</h2>
<p>Bonjour {{supervisor_name}},</p>
<p>La proposition de plan de contrôles de <strong>{{site_name}}</strong> pour la semaine du <strong>{{week_start}}</strong> est prête : {{targets_count}} entreprises pour {{agents_count}} inspecteurs (dont {{carried_count}} non visitées la semaine précédente).</p>
<p>Examinez-la, ajustez-la et approuvez-la dans Facil (Inspections &gt; Missions &gt; Plan hebdomadaire). Rien n'est créé sans votre approbation.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Ce message est automatique. Merci de ne pas y répondre.</p>
</div>$fr$,
    $en$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Weekly plan to validate</h2>
<p>Dear {{supervisor_name}},</p>
<p>The control plan proposal for <strong>{{site_name}}</strong> for the week of <strong>{{week_start}}</strong> is ready: {{targets_count}} companies for {{agents_count}} inspectors (including {{carried_count}} not visited the previous week).</p>
<p>Review, adjust and approve it in Facil (Inspections &gt; Missions &gt; Weekly plan). Nothing is created without your approval.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automatic message. Please do not reply.</p>
</div>$en$
),
(
    'field_plan_approved',
    $fr$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Bonjour {{supervisor_name}},</p>
<p>Le plan de <strong>{{site_name}}</strong> pour la semaine du {{week_start}} a été approuvé : {{missions_count}} missions, {{targets_count}} entreprises, {{agents_count}} inspecteurs. Les inspecteurs ont été notifiés.</p>
</div>$fr$,
    $en$<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Dear {{supervisor_name}},</p>
<p>The plan for <strong>{{site_name}}</strong> for the week of {{week_start}} has been approved: {{missions_count}} missions, {{targets_count}} companies, {{agents_count}} inspectors. The inspectors have been notified.</p>
</div>$en$
)
) AS v(code, fr, en)
WHERE t.template_code = v.code
  AND (t.html_content_fr IS NULL OR t.html_content_en IS NULL);

COMMIT;
