-- Migration 357: field control planning (phase M7) + mission notifications (M4).
--
-- M7 — risk-based planning of field controls:
--   agent_absences        : leave / training / sick days of field agents. The
--                           planner and the availability views skip them.
--   field_plan_drafts     : weekly plan PROPOSAL per site (status draft). The
--                           supervisor edits then approves it; approval is
--                           never automatic (decision 2026-12-19).
--   field_plan_draft_items: one target licence of a draft (agent + day + order
--                           + risk score and its reasons).
--   mission_targets       : the companies a mission must control, in order.
--                           A trigger on field_inspections marks a target
--                           visited when its inspection is done in the mission.
--   mission_templates.anchor_date : biweekly recurrence anchored on a date
--                           (ISO week parity shifted at year end).
--   field_missions.plan_draft_id  : mission created by a plan approval.
--   system_rules          : FIELD_COVERAGE_DAYS (each licence controlled at
--                           least once in that window, default 365),
--                           FIELD_PLAN_GENERATION_WEEKDAY (day the weekly
--                           proposal for next week is generated, 0 = Monday).
--
-- M4 — e-mail / SMS templates of the mission and plan events (they did not
-- exist: e-mails were skipped, SMS refused). Push notifications reuse the
-- e-mail template (subject = title, text = body).
--
-- Idempotent (IF NOT EXISTS / NOT EXISTS guards).
BEGIN;

-- ------------------------------------------------------------ absences
CREATE TABLE IF NOT EXISTS agent_absences (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_profile_id uuid NOT NULL REFERENCES agent_profiles(id) ON DELETE CASCADE,
    agent_id uuid NOT NULL REFERENCES users(id),
    date_from date NOT NULL,
    date_to date NOT NULL,
    reason varchar(20) NOT NULL DEFAULT 'leave'
        CHECK (reason IN ('leave', 'sick', 'training', 'mission', 'other')),
    notes text,
    created_by uuid NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT NOW(),
    cancelled_at timestamptz,
    cancelled_by uuid REFERENCES users(id),
    CHECK (date_to >= date_from),
    CHECK (date_to - date_from <= 366)
);
CREATE INDEX IF NOT EXISTS idx_agent_absences_agent_dates
    ON agent_absences (agent_id, date_from, date_to) WHERE cancelled_at IS NULL;

-- ------------------------------------------------------------ plan drafts
CREATE TABLE IF NOT EXISTS field_plan_drafts (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entity_id uuid NOT NULL REFERENCES entities(id),
    entity_location_id uuid NOT NULL REFERENCES entity_locations(id),
    week_start date NOT NULL CHECK (EXTRACT(ISODOW FROM week_start) = 1),
    status varchar(20) NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'approved', 'discarded')),
    generated_by varchar(10) NOT NULL DEFAULT 'user'
        CHECK (generated_by IN ('job', 'user', 'assistant')),
    generated_by_user uuid REFERENCES users(id),
    summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    approved_by uuid REFERENCES users(id),
    approved_at timestamptz,
    discarded_by uuid REFERENCES users(id),
    discarded_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT NOW(),
    updated_at timestamptz NOT NULL DEFAULT NOW()
);
-- One live proposal (draft or approved) per site and week.
CREATE UNIQUE INDEX IF NOT EXISTS uq_field_plan_site_week_live
    ON field_plan_drafts (entity_location_id, week_start)
    WHERE status IN ('draft', 'approved');
CREATE INDEX IF NOT EXISTS idx_field_plan_entity_week
    ON field_plan_drafts (entity_id, week_start DESC);

CREATE TABLE IF NOT EXISTS field_plan_draft_items (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    draft_id uuid NOT NULL REFERENCES field_plan_drafts(id) ON DELETE CASCADE,
    license_id uuid NOT NULL REFERENCES commercial_licenses(id),
    company_id uuid NOT NULL REFERENCES companies(id),
    agent_id uuid REFERENCES users(id),
    planned_date date,
    planned_order int NOT NULL DEFAULT 0,
    risk_score numeric(5,1) NOT NULL DEFAULT 0,
    risk_reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    carried_from_target_id uuid,
    added_manually boolean NOT NULL DEFAULT false,
    removed boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT NOW(),
    updated_at timestamptz NOT NULL DEFAULT NOW(),
    UNIQUE (draft_id, license_id)
);
CREATE INDEX IF NOT EXISTS idx_field_plan_items_draft
    ON field_plan_draft_items (draft_id, planned_date, agent_id, planned_order);

-- ------------------------------------------------------------ missions
ALTER TABLE field_missions
    ADD COLUMN IF NOT EXISTS plan_draft_id uuid REFERENCES field_plan_drafts(id);
CREATE INDEX IF NOT EXISTS idx_field_missions_plan_draft
    ON field_missions (plan_draft_id) WHERE plan_draft_id IS NOT NULL;

ALTER TABLE mission_templates
    ADD COLUMN IF NOT EXISTS anchor_date date;
COMMENT ON COLUMN mission_templates.anchor_date IS
    'Biweekly templates run on weeks (anchor_date week + 2n). NULL = week of created_at.';

CREATE TABLE IF NOT EXISTS mission_targets (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    mission_id uuid NOT NULL REFERENCES field_missions(id) ON DELETE CASCADE,
    license_id uuid NOT NULL REFERENCES commercial_licenses(id),
    company_id uuid NOT NULL REFERENCES companies(id),
    agent_id uuid REFERENCES users(id),
    planned_order int NOT NULL DEFAULT 0,
    status varchar(20) NOT NULL DEFAULT 'planned'
        CHECK (status IN ('planned', 'visited', 'missed', 'replanned')),
    inspection_id uuid REFERENCES field_inspections(id),
    risk_score numeric(5,1) NOT NULL DEFAULT 0,
    risk_reasons jsonb NOT NULL DEFAULT '[]'::jsonb,
    draft_item_id uuid,
    carried_from_target_id uuid REFERENCES mission_targets(id),
    visited_at timestamptz,
    closed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT NOW(),
    updated_at timestamptz NOT NULL DEFAULT NOW(),
    UNIQUE (mission_id, license_id)
);
CREATE INDEX IF NOT EXISTS idx_mission_targets_mission
    ON mission_targets (mission_id, agent_id, planned_order);
CREATE INDEX IF NOT EXISTS idx_mission_targets_license_open
    ON mission_targets (license_id) WHERE status IN ('planned', 'missed');

-- Planning reads (risk score): last inspection per licence & entity, MED.
CREATE INDEX IF NOT EXISTS idx_fi_license_entity_date
    ON field_inspections (license_id, entity_id, inspection_date DESC)
    WHERE status <> 'cancelled';

-- A target is visited when an inspection on its licence, done by the
-- mission, leaves in_progress (completed, MED, seal…). Covers every code
-- path that creates or closes an inspection.
CREATE OR REPLACE FUNCTION trg_mission_target_visited() RETURNS trigger AS $$
BEGIN
    IF NEW.mission_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.status = 'cancelled' THEN
        -- A cancelled inspection releases its target (still to visit).
        UPDATE mission_targets
        SET inspection_id = NULL, updated_at = NOW()
        WHERE mission_id = NEW.mission_id AND license_id = NEW.license_id
          AND inspection_id = NEW.id AND status = 'planned';
        RETURN NEW;
    END IF;
    IF NEW.status = 'in_progress' THEN
        UPDATE mission_targets
        SET inspection_id = NEW.id, updated_at = NOW()
        WHERE mission_id = NEW.mission_id AND license_id = NEW.license_id
          AND status = 'planned' AND inspection_id IS NULL;
        RETURN NEW;
    END IF;
    UPDATE mission_targets
    SET status = 'visited', inspection_id = NEW.id,
        visited_at = COALESCE(visited_at, NOW()), closed_at = NOW(), updated_at = NOW()
    WHERE mission_id = NEW.mission_id AND license_id = NEW.license_id
      AND status IN ('planned', 'missed');
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_field_inspection_mission_target ON field_inspections;
CREATE TRIGGER trg_field_inspection_mission_target
    AFTER INSERT OR UPDATE OF status, mission_id ON field_inspections
    FOR EACH ROW EXECUTE FUNCTION trg_mission_target_visited();

-- A mission closed (completed, cancelled — by the supervisor, the agent's
-- last check-out or the stale cleanup job) leaves its unvisited targets
-- 'missed': the next weekly proposal carries them over.
CREATE OR REPLACE FUNCTION trg_mission_targets_missed() RETURNS trigger AS $$
BEGIN
    IF NEW.status IN ('completed', 'cancelled') AND OLD.status IS DISTINCT FROM NEW.status THEN
        UPDATE mission_targets
        SET status = 'missed', closed_at = NOW(), updated_at = NOW()
        WHERE mission_id = NEW.id AND status = 'planned';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_field_mission_targets_missed ON field_missions;
CREATE TRIGGER trg_field_mission_targets_missed
    AFTER UPDATE OF status ON field_missions
    FOR EACH ROW EXECUTE FUNCTION trg_mission_targets_missed();

-- ------------------------------------------------------------ rules
INSERT INTO system_rules (rule_code, rule_category, name_es, name_fr, name_en,
                          description, rule_value, value_type)
SELECT v.code, 'compliance', v.es, v.fr, v.en, v.descr, v.val::jsonb, 'number'
FROM (VALUES
    ('FIELD_COVERAGE_DAYS',
     'Cobertura de control de campo (días)', 'Couverture des contrôles terrain (jours)',
     'Field control coverage (days)',
     'Each licence must be controlled at least once within this number of days '
     '(weekly plan proposal, coverage indicator).', '365'),
    ('FIELD_PLAN_GENERATION_WEEKDAY',
     'Día de generación del plan semanal', 'Jour de génération du plan hebdomadaire',
     'Weekly plan generation day',
     'Day (0 = Monday) on which next week''s plan proposal is generated per site. '
     'A proposal is never approved automatically.', '3')
) AS v(code, es, fr, en, descr, val)
WHERE NOT EXISTS (SELECT 1 FROM system_rules r WHERE r.rule_code = v.code);

-- ------------------------------------------------------------ e-mails (M4)
INSERT INTO email_templates (
    template_code, name_es, name_fr, name_en,
    subject_es, subject_fr, subject_en,
    description_es, description_fr, description_en,
    variables, category, is_active, html_content
)
SELECT v.code, v.n_es, v.n_fr, v.n_en, v.s_es, v.s_fr, v.s_en,
       v.d_es, v.d_fr, v.d_en, v.vars::jsonb, 'inspections', true, v.html
FROM (VALUES
(
    'mission_agent_assigned',
    'Asignación a misión', 'Affectation à une mission', 'Mission assignment',
    'Misión {{mission_title}} el {{mission_date}}', 'Mission {{mission_title}} le {{mission_date}}',
    'Mission {{mission_title}} on {{mission_date}}',
    'Un inspector fue asignado a una misión de campo.', 'Un inspecteur a été affecté à une mission terrain.',
    'An inspector was assigned to a field mission.',
    '["agent_name", "mission_title", "mission_date", "zone_names", "target_inspections", "supervisor_name"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Nueva misión de campo</h2>
<p>Estimado/a {{agent_name}},</p>
<p>Fue asignado/a a la misión <strong>{{mission_title}}</strong> del <strong>{{mission_date}}</strong>.</p>
<p>Zonas: {{zone_names}}<br>Objetivo: {{target_inspections}} controles<br>Supervisor: {{supervisor_name}}</p>
<p>Consulte su itinerario en la aplicación Inspector.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'mission_started',
    'Misión iniciada', 'Mission démarrée', 'Mission started',
    'La misión {{mission_title}} comenzó', 'La mission {{mission_title}} a démarré',
    'Mission {{mission_title}} started',
    'Aviso de inicio de misión a los inspectores.', 'Avis de démarrage de mission aux inspecteurs.',
    'Mission start notice to inspectors.',
    '["agent_name", "mission_title", "mission_date", "zone_names", "target_inspections"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>La misión <strong>{{mission_title}}</strong> del {{mission_date}} está en curso. Zonas: {{zone_names}}. Objetivo: {{target_inspections}} controles.</p>
</div>'
),
(
    'mission_completed_summary',
    'Resumen de misión', 'Bilan de mission', 'Mission summary',
    'Misión {{mission_title}} terminada: {{actual_inspections}}/{{target_inspections}}',
    'Mission {{mission_title}} terminée : {{actual_inspections}}/{{target_inspections}}',
    'Mission {{mission_title}} completed: {{actual_inspections}}/{{target_inspections}}',
    'Balance de una misión cerrada para el supervisor.', 'Bilan d''une mission clôturée pour le superviseur.',
    'Summary of a closed mission for the supervisor.',
    '["supervisor_name", "mission_title", "mission_date", "actual_inspections", "target_inspections", "agent_count", "conforme_count", "non_conforme_count", "collected_amount", "targets_visited", "targets_missed", "zone_names"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Misión terminada</h2>
<p>Estimado/a {{supervisor_name}},</p>
<p>La misión <strong>{{mission_title}}</strong> del {{mission_date}} fue cerrada.</p>
<ul>
<li>Controles: {{actual_inspections}} / {{target_inspections}} ({{agent_count}} agentes)</li>
<li>Conformes: {{conforme_count}} · No conformes: {{non_conforme_count}}</li>
<li>Objetivos visitados: {{targets_visited}} · No visitados (se replanifican): {{targets_missed}}</li>
<li>Cobrado en efectivo: {{collected_amount}} XAF</li>
</ul>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'mission_cancelled',
    'Misión anulada', 'Mission annulée', 'Mission cancelled',
    'Misión {{mission_title}} del {{mission_date}} anulada', 'Mission {{mission_title}} du {{mission_date}} annulée',
    'Mission {{mission_title}} of {{mission_date}} cancelled',
    'Aviso de anulación de misión.', 'Avis d''annulation de mission.', 'Mission cancellation notice.',
    '["agent_name", "mission_title", "mission_date", "cancellation_reason"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Estimado/a {{agent_name}},</p>
<p>La misión <strong>{{mission_title}}</strong> del {{mission_date}} fue anulada. {{cancellation_reason}}</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'mission_daily_reminder',
    'Recordatorio de misión', 'Rappel de mission', 'Mission reminder',
    'Mañana: misión {{mission_title}}', 'Demain : mission {{mission_title}}', 'Tomorrow: mission {{mission_title}}',
    'Recordatorio la víspera de una misión.', 'Rappel la veille d''une mission.', 'Reminder the day before a mission.',
    '["agent_name", "mission_title", "mission_date", "zone_names", "target_inspections"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Recordatorio: misión {{mission_title}} el {{mission_date}}. Zonas: {{zone_names}}. Objetivo: {{target_inspections}} controles.</p>
</div>'
),
(
    'field_plan_draft_ready',
    'Propuesta de plan semanal', 'Proposition de plan hebdomadaire', 'Weekly plan proposal',
    'Plan de controles de la semana del {{week_start}} por validar',
    'Plan de contrôles de la semaine du {{week_start}} à valider',
    'Control plan for the week of {{week_start}} to validate',
    'Una propuesta de plan semanal espera la validación del supervisor.',
    'Une proposition de plan hebdomadaire attend la validation du superviseur.',
    'A weekly plan proposal awaits the supervisor''s validation.',
    '["supervisor_name", "site_name", "week_start", "targets_count", "agents_count", "carried_count"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Plan semanal por validar</h2>
<p>Estimado/a {{supervisor_name}},</p>
<p>La propuesta de plan de controles de <strong>{{site_name}}</strong> para la semana del <strong>{{week_start}}</strong> está lista: {{targets_count}} empresas para {{agents_count}} inspectores (de ellas {{carried_count}} no visitadas la semana anterior).</p>
<p>Revísela, ajústela y apruébela en Facil (Inspecciones &gt; Misiones &gt; Plan semanal). Nada se crea sin su aprobación.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
),
(
    'field_plan_approved',
    'Plan semanal aprobado', 'Plan hebdomadaire approuvé', 'Weekly plan approved',
    'Plan de la semana del {{week_start}} aprobado', 'Plan de la semaine du {{week_start}} approuvé',
    'Plan for the week of {{week_start}} approved',
    'Confirmación de la aprobación de un plan semanal.', 'Confirmation de l''approbation d''un plan hebdomadaire.',
    'Confirmation of a weekly plan approval.',
    '["supervisor_name", "site_name", "week_start", "missions_count", "targets_count", "agents_count"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<p>Estimado/a {{supervisor_name}},</p>
<p>El plan de <strong>{{site_name}}</strong> para la semana del {{week_start}} fue aprobado: {{missions_count}} misiones, {{targets_count}} empresas, {{agents_count}} inspectores. Los inspectores fueron notificados.</p>
</div>'
)
) AS v(code, n_es, n_fr, n_en, s_es, s_fr, s_en, d_es, d_fr, d_en, vars, html)
WHERE NOT EXISTS (SELECT 1 FROM email_templates t WHERE t.template_code = v.code);

-- ------------------------------------------------------------ SMS (M4)
INSERT INTO sms_templates (
    template_code, name_es, name_fr, name_en,
    content_es, content_fr, content_en,
    variables, category, max_segments, is_active
)
SELECT v.code, v.n_es, v.n_fr, v.n_en, v.c_es, v.c_fr, v.c_en, v.vars::jsonb,
       'inspections', 2, true
FROM (VALUES
(
    'MISSION_ASSIGNED',
    'Asignacion a mision', 'Affectation mission', 'Mission assignment',
    'FACIL: mision {{mission_title}} el {{mission_date}}. Objetivo: {{target_inspections}} controles. Vea su itinerario en Inspector.',
    'FACIL: mission {{mission_title}} le {{mission_date}}. Objectif : {{target_inspections}} controles. Voir votre itineraire dans Inspector.',
    'FACIL: mission {{mission_title}} on {{mission_date}}. Target: {{target_inspections}} controls. See your itinerary in Inspector.',
    '["mission_title", "mission_date", "target_inspections"]'
),
(
    'MISSION_CANCELLED_SMS',
    'Mision anulada', 'Mission annulee', 'Mission cancelled',
    'FACIL: la mision {{mission_title}} del {{mission_date}} fue anulada.',
    'FACIL: la mission {{mission_title}} du {{mission_date}} est annulee.',
    'FACIL: mission {{mission_title}} of {{mission_date}} was cancelled.',
    '["mission_title", "mission_date"]'
),
(
    'MISSION_REMINDER',
    'Recordatorio de mision', 'Rappel mission', 'Mission reminder',
    'FACIL: manana mision {{mission_title}} ({{mission_date}}). Objetivo: {{target_inspections}} controles.',
    'FACIL: demain mission {{mission_title}} ({{mission_date}}). Objectif : {{target_inspections}} controles.',
    'FACIL: tomorrow mission {{mission_title}} ({{mission_date}}). Target: {{target_inspections}} controls.',
    '["mission_title", "mission_date", "target_inspections"]'
)
) AS v(code, n_es, n_fr, n_en, c_es, c_fr, c_en, vars)
WHERE NOT EXISTS (SELECT 1 FROM sms_templates t WHERE t.template_code = v.code);

COMMIT;
