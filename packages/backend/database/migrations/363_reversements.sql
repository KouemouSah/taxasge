-- 363 — F3: reversements (transfers of collected shares to their beneficiary)
--
-- Decisions validated 2026-12-21 (.claude/plans/F3_REVERSEMENTS_2026-12-21.md):
-- R1. Only entities with their own budget receive reversements
--     (policy 'transfer': AYUNTAMIENTO, CAMARA_COMERCIO). Ministries,
--     departments and TESORO are the State budget (unity of cash):
--     policy 'state_budget', nothing is transferred.
-- R2. One beneficiary share per payment for EVERY payment, not only
--     licences: payment_allocations for licence single payments, otherwise
--     the whole payment goes to the entity of its service request.
--     Debtor = frozen collector (F2), creditor = beneficiary.
-- R3. A share is reversable once the money is really held: cash / check
--     once counted by a supervisor (accounting_status booked|deposited),
--     electronic once completed. A payment reversed after its share was
--     transferred produces a NEGATIVE line in a later batch; an executed
--     batch is never modified.
-- R4. draft → submitted → approved (four eyes) → executed (transfer
--     reference + proof) → confirmed (beneficiary). Cancel up to approved
--     releases the lines. A share is in at most ONE active line.

BEGIN;

-- RBAC audit triggers (roles / role_permissions) need an actor.
DO $$
DECLARE
    v_actor uuid;
BEGIN
    SELECT u.id INTO v_actor
    FROM users u
    JOIN roles r ON r.id = u.role_id
    WHERE r.code IN ('super_admin', 'admin') AND u.status = 'active'
    ORDER BY (r.code = 'super_admin') DESC, u.created_at
    LIMIT 1;
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'Migration 363: no active admin account to attribute the audit trail to';
    END IF;
    PERFORM set_config('app.current_user_id', v_actor::text, true);
END $$;

-- ------------------------------------------------------------ 1 policies
CREATE TABLE IF NOT EXISTS entity_reversement_policies (
    entity_code    varchar(50) PRIMARY KEY REFERENCES entities(code) ON UPDATE CASCADE,
    policy         varchar(20) NOT NULL CHECK (policy IN ('transfer', 'state_budget')),
    effective_from date        NOT NULL DEFAULT current_date,
    notes          text,
    updated_by     uuid REFERENCES users(id),
    updated_at     timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE entity_reversement_policies IS
  'F3: transfer = the entity has its own budget and receives its collected shares; '
  'state_budget = State revenue kept by TESORO. No row = parent entity policy, else state_budget.';

INSERT INTO entity_reversement_policies (entity_code, policy, notes)
SELECT e.code, 'transfer', 'Own budget (decision 2026-12-21)'
FROM entities e
WHERE e.code IN ('AYUNTAMIENTO', 'CAMARA_COMERCIO')
ON CONFLICT (entity_code) DO NOTHING;

-- Policy of an entity: own row, else the nearest parent row, else State budget.
CREATE OR REPLACE FUNCTION entity_reversement_policy(p_entity text)
RETURNS text LANGUAGE sql STABLE AS $$
    WITH RECURSIVE chain AS (
        SELECT e.code, e.parent_entity_id, 0 AS depth
        FROM entities e WHERE e.code = upper(p_entity)
        UNION ALL
        SELECT p.code, p.parent_entity_id, c.depth + 1
        FROM entities p JOIN chain c ON p.id = c.parent_entity_id
        WHERE c.depth < 10
    )
    SELECT COALESCE((
        SELECT erp.policy FROM chain c
        JOIN entity_reversement_policies erp ON erp.entity_code = c.code
        ORDER BY c.depth LIMIT 1), 'state_budget')
$$;

-- Primary reversement account of an entity (MOCK accounts included: the
-- service refuses to execute towards them in production).
CREATE OR REPLACE FUNCTION entity_reversement_account(p_entity text)
RETURNS uuid LANGUAGE sql STABLE AS $$
    SELECT id FROM entity_bank_accounts
    WHERE entity_code = upper(p_entity) AND accepts_reversement AND is_active
    ORDER BY is_primary_reversement DESC, is_mock, created_at
    LIMIT 1
$$;

-- ------------------------------------------------------------ 2 shares
-- share_kind 'allocation' → share_id = payment_allocations.id
-- share_kind 'payment'    → share_id = service_payments.id (no allocation)
CREATE OR REPLACE VIEW v_payment_shares AS
SELECT 'allocation'::text                         AS share_kind,
       pa.id                                       AS share_id,
       sp.id                                       AS payment_id,
       upper(pa.beneficiary_entity_code)::text     AS beneficiary_entity_code,
       upper(COALESCE(sp.collector_entity_code, sp.entity_code))::text AS collector_entity_code,
       (pa.amount + pa.penalty_amount)             AS amount,
       sp.currency,
       sp.payment_method::text                     AS payment_method,
       sp.status::text                             AS payment_status,
       sp.accounting_status,
       CASE WHEN sp.payment_method::text IN ('cash', 'check') THEN sp.booked_at
            ELSE COALESCE(pa.applied_at, sp.paid_at) END AS held_at,
       COALESCE(CASE WHEN sp.payment_method::text IN ('cash', 'check')
                     THEN sp.accounting_status IN ('booked', 'deposited')
                 ELSE sp.status::text = 'completed' END, false)
        AND pa.applied_at IS NOT NULL               AS is_held,
       (sp.status::text = 'refunded' OR COALESCE(sp.accounting_status, '') = 'reversed') AS is_reversed
FROM payment_allocations pa
JOIN service_payments sp ON sp.id = pa.payment_id
UNION ALL
SELECT 'payment', sp.id, sp.id,
       upper(COALESCE(sr.entity_code, sp.entity_code)),
       upper(COALESCE(sp.collector_entity_code, sp.entity_code)),
       sp.total_amount, sp.currency, sp.payment_method::text, sp.status::text,
       sp.accounting_status,
       CASE WHEN sp.payment_method::text IN ('cash', 'check') THEN sp.booked_at
            ELSE sp.paid_at END,
       COALESCE(CASE WHEN sp.payment_method::text IN ('cash', 'check')
                     THEN sp.accounting_status IN ('booked', 'deposited')
                 ELSE sp.status::text = 'completed' END, false),
       (sp.status::text = 'refunded' OR COALESCE(sp.accounting_status, '') = 'reversed')
FROM service_payments sp
LEFT JOIN service_requests sr ON sr.id = sp.service_request_id
WHERE sp.total_amount > 0
  AND NOT EXISTS (SELECT 1 FROM payment_allocations pa WHERE pa.payment_id = sp.id);

COMMENT ON VIEW v_payment_shares IS
  'F3: beneficiary share of every payment (allocations for licences, whole payment otherwise). '
  'is_held = money really held by the collector (cash counted / electronic completed).';

-- ------------------------------------------------------------ 3 batches
CREATE TABLE IF NOT EXISTS reversement_batches (
    id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    reference               varchar(40) NOT NULL UNIQUE,
    debtor_entity_code      varchar(50) NOT NULL REFERENCES entities(code) ON UPDATE CASCADE,
    beneficiary_entity_code varchar(50) NOT NULL REFERENCES entities(code) ON UPDATE CASCADE,
    period_start            date        NOT NULL,
    period_end              date        NOT NULL,
    origin                  varchar(10) NOT NULL DEFAULT 'manual' CHECK (origin IN ('auto', 'manual')),
    status                  varchar(12) NOT NULL DEFAULT 'draft'
                            CHECK (status IN ('draft', 'submitted', 'approved', 'executed',
                                              'confirmed', 'cancelled')),
    currency                varchar(3)  NOT NULL DEFAULT 'XAF',
    total_amount            numeric(15,2) NOT NULL DEFAULT 0,
    lines_count             integer     NOT NULL DEFAULT 0,
    destination_account_id  uuid REFERENCES entity_bank_accounts(id),
    source_account_id       uuid REFERENCES entity_bank_accounts(id),
    transfer_reference      varchar(100),
    value_date              date,
    proof_file_path         text,
    proof_sha256            varchar(64),
    notes                   text,
    created_by              uuid REFERENCES users(id),
    submitted_by            uuid REFERENCES users(id),
    submitted_at            timestamptz,
    approved_by             uuid REFERENCES users(id),
    approved_at             timestamptz,
    executed_by             uuid REFERENCES users(id),
    executed_at             timestamptz,
    confirmed_by            uuid REFERENCES users(id),
    confirmed_at            timestamptz,
    confirmation_note       text,
    cancelled_by            uuid REFERENCES users(id),
    cancelled_at            timestamptz,
    cancel_reason           text,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT rb_parties CHECK (debtor_entity_code <> beneficiary_entity_code),
    CONSTRAINT rb_period CHECK (period_end >= period_start),
    -- Four eyes, enforced by the database as well as the service.
    CONSTRAINT rb_four_eyes CHECK (approved_by IS NULL
        OR (approved_by IS DISTINCT FROM submitted_by AND approved_by IS DISTINCT FROM created_by)),
    CONSTRAINT rb_approved CHECK (status NOT IN ('approved', 'executed', 'confirmed')
        OR (approved_by IS NOT NULL AND approved_at IS NOT NULL)),
    CONSTRAINT rb_executed CHECK (status NOT IN ('executed', 'confirmed')
        OR (executed_by IS NOT NULL AND transfer_reference IS NOT NULL AND value_date IS NOT NULL
            AND destination_account_id IS NOT NULL)),
    CONSTRAINT rb_cancelled CHECK (status <> 'cancelled'
        OR (cancelled_at IS NOT NULL AND length(btrim(COALESCE(cancel_reason, ''))) >= 10))
);
CREATE INDEX IF NOT EXISTS idx_rb_status ON reversement_batches (status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_rb_beneficiary ON reversement_batches (beneficiary_entity_code, period_start DESC);
-- One live batch per (debtor, beneficiary, period): the monthly job and a
-- manual creation can never produce two transfers for the same month.
CREATE UNIQUE INDEX IF NOT EXISTS uq_rb_live_period
    ON reversement_batches (debtor_entity_code, beneficiary_entity_code, period_start, period_end)
    WHERE status <> 'cancelled';

CREATE TABLE IF NOT EXISTS reversement_lines (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    batch_id     uuid NOT NULL REFERENCES reversement_batches(id) ON DELETE CASCADE,
    share_kind   varchar(12) NOT NULL CHECK (share_kind IN ('allocation', 'payment')),
    share_id     uuid NOT NULL,
    payment_id   uuid NOT NULL REFERENCES service_payments(id),
    line_type    varchar(10) NOT NULL CHECK (line_type IN ('share', 'reversal')),
    amount       numeric(15,2) NOT NULL,
    held_at      timestamptz,
    line_status  varchar(10) NOT NULL DEFAULT 'active' CHECK (line_status IN ('active', 'released')),
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT rl_sign CHECK ((line_type = 'share' AND amount > 0) OR (line_type = 'reversal' AND amount < 0))
);
CREATE INDEX IF NOT EXISTS idx_rl_batch ON reversement_lines (batch_id);
CREATE INDEX IF NOT EXISTS idx_rl_payment ON reversement_lines (payment_id);
-- A share is transferred once, and its reversal is deducted once.
CREATE UNIQUE INDEX IF NOT EXISTS uq_rl_active_share
    ON reversement_lines (share_kind, share_id, line_type)
    WHERE line_status = 'active';

CREATE TABLE IF NOT EXISTS reversement_events (
    id          bigserial PRIMARY KEY,
    batch_id    uuid NOT NULL REFERENCES reversement_batches(id) ON DELETE CASCADE,
    action      varchar(20) NOT NULL,
    from_status varchar(12),
    to_status   varchar(12),
    actor_id    uuid REFERENCES users(id),
    details     jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_re_batch ON reversement_events (batch_id, created_at);

-- ------------------------------------------------------------ 4 rules
INSERT INTO system_rules (rule_code, rule_category, name_es, name_fr, name_en,
                          description, rule_value, value_type)
SELECT v.code, 'workflow', v.es, v.fr, v.en, v.descr, v.val::jsonb, 'number'
FROM (VALUES
    ('REVERSEMENT_PROPOSAL_DAY',
     'Día de propuesta de reversiones', 'Jour de proposition des reversements',
     'Reversement proposal day',
     'Day of the month on which draft reversement batches of the previous month are '
     'proposed. A proposal is never approved automatically.', '2'),
    ('REVERSEMENT_EXECUTION_SLA_DAYS',
     'Plazo de ejecución de reversiones (días)', 'Délai d''exécution des reversements (jours)',
     'Reversement execution deadline (days)',
     'An approved batch not executed after this number of days is escalated to '
     'treasury supervisors.', '10')
) AS v(code, es, fr, en, descr, val)
WHERE NOT EXISTS (SELECT 1 FROM system_rules r WHERE r.rule_code = v.code);

-- ------------------------------------------------------------ 5 permissions
INSERT INTO permissions (name, resource, action, description, is_critical, module_name)
SELECT v.name, v.resource, v.action, v.descr, v.critical, 'treasury'
FROM (VALUES
    ('treasury.prepare_reversement', 'treasury', 'prepare_reversement',
     'Preparar, enviar y ejecutar lotes de reversión a las entidades beneficiarias', true),
    ('treasury.approve_reversement', 'treasury', 'approve_reversement',
     'Aprobar o anular lotes de reversión (cuatro ojos: nunca el preparador)', true)
) AS v(name, resource, action, descr, critical)
WHERE NOT EXISTS (SELECT 1 FROM permissions p WHERE p.name = v.name);

WITH wanted(role_code, perm_name) AS (
    VALUES ('supervisor_tesoro', 'treasury.prepare_reversement'),
           ('supervisor_tesoro', 'treasury.approve_reversement'),
           ('super_admin', 'treasury.prepare_reversement'),
           ('super_admin', 'treasury.approve_reversement')
)
INSERT INTO role_permissions (role_id, permission_id, granted)
SELECT r.id, p.id, true
FROM wanted w
JOIN roles r ON r.code = w.role_code
JOIN permissions p ON p.name = w.perm_name
WHERE NOT EXISTS (
    SELECT 1 FROM role_permissions rp
    WHERE rp.role_id = r.id AND rp.permission_id = p.id
);

-- ------------------------------------------------------------ 6 menus
-- Treasury supervisors prepare / approve; supervisors of beneficiary
-- entities follow their transfers and confirm receipt (read + confirm).
UPDATE roles r
SET menu_config = jsonb_set(r.menu_config, '{menus}', (
        SELECT jsonb_agg(
            CASE
              WHEN m->>'id' = 'cash'
                   AND NOT (m->'items' @> '[{"id":"reversements"}]'::jsonb)
              THEN jsonb_set(m, '{items}', (m->'items') || jsonb_build_array(jsonb_build_object(
                    'id', 'reversements', 'href', '/dashboard/agent/treasury/reversements',
                    'icon', 'ArrowRightLeft', 'titleKey', 'treasury.nav.reversements',
                    'permission', 'cash_report.view')))
              ELSE m END ORDER BY ord)
        FROM jsonb_array_elements(r.menu_config->'menus') WITH ORDINALITY AS t(m, ord)))
WHERE r.code IN ('supervisor_tesoro', 'supervisor_ayuntamiento', 'supervisor_camara')
  AND r.menu_config ? 'menus';

-- ------------------------------------------------------------ 7 e-mails
INSERT INTO email_templates (
    template_code, name_es, name_fr, name_en,
    subject_es, subject_fr, subject_en,
    description_es, description_fr, description_en,
    variables, category, is_active, html_content, html_content_fr, html_content_en
)
SELECT v.code, v.n_es, v.n_fr, v.n_en, v.s_es, v.s_fr, v.s_en,
       v.d_es, v.d_fr, v.d_en, v.vars::jsonb, 'treasury', true, v.h_es, v.h_fr, v.h_en
FROM (VALUES
(
    'reversement_to_approve',
    'Reversión por aprobar', 'Reversement à approuver', 'Reversement to approve',
    'Reversión {{reference}} por aprobar', 'Reversement {{reference}} à approuver',
    'Reversement {{reference}} to approve',
    'Un lote de reversión fue enviado para aprobación.', 'Un lot de reversement a été soumis à approbation.',
    'A reversement batch was submitted for approval.',
    '["user_name", "reference", "beneficiary", "period", "amount"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Reversión por aprobar</h2>
<p>Estimado/a {{user_name}},</p>
<p>El lote <strong>{{reference}}</strong> a favor de <strong>{{beneficiary}}</strong> ({{period}}) por <strong>{{amount}} XAF</strong> espera su aprobación.</p>
<p>No puede aprobar un lote que usted mismo preparó o envió.</p>
<p>Facil &gt; Tesorería &gt; Reversiones.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Reversement à approuver</h2>
<p>Bonjour {{user_name}},</p>
<p>Le lot <strong>{{reference}}</strong> en faveur de <strong>{{beneficiary}}</strong> ({{period}}) d''un montant de <strong>{{amount}} XAF</strong> attend votre approbation.</p>
<p>Vous ne pouvez pas approuver un lot que vous avez préparé ou soumis.</p>
<p>Facil &gt; Trésorerie &gt; Reversements.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Message automatique. Merci de ne pas répondre.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#1d4ed8">Reversement to approve</h2>
<p>Dear {{user_name}},</p>
<p>Batch <strong>{{reference}}</strong> for <strong>{{beneficiary}}</strong> ({{period}}), amount <strong>{{amount}} XAF</strong>, awaits your approval.</p>
<p>You cannot approve a batch you prepared or submitted.</p>
<p>Facil &gt; Treasury &gt; Reversements.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automated message. Do not reply.</p>
</div>'
),
(
    'reversement_executed',
    'Reversión ejecutada', 'Reversement exécuté', 'Reversement executed',
    'Reversión {{reference}} transferida', 'Reversement {{reference}} viré', 'Reversement {{reference}} transferred',
    'Se ordenó la transferencia de un lote de reversión a la entidad beneficiaria.',
    'Le virement d''un lot de reversement vers l''entité bénéficiaire a été ordonné.',
    'The transfer of a reversement batch to the beneficiary entity was ordered.',
    '["user_name", "reference", "beneficiary", "period", "amount", "transfer_reference", "value_date", "account"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#15803d">Reversión transferida</h2>
<p>Estimado/a {{user_name}},</p>
<p>El Tesoro transfirió <strong>{{amount}} XAF</strong> (lote {{reference}}, {{period}}) a la cuenta {{account}} de {{beneficiary}}.</p>
<p>Referencia de transferencia: {{transfer_reference}} — fecha valor {{value_date}}.</p>
<p>Confirme la recepción en Facil &gt; Tesorería &gt; Reversiones.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#15803d">Reversement viré</h2>
<p>Bonjour {{user_name}},</p>
<p>Le Trésor a viré <strong>{{amount}} XAF</strong> (lot {{reference}}, {{period}}) sur le compte {{account}} de {{beneficiary}}.</p>
<p>Référence du virement : {{transfer_reference}} — date de valeur {{value_date}}.</p>
<p>Confirmez la réception dans Facil &gt; Trésorerie &gt; Reversements.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Message automatique. Merci de ne pas répondre.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#15803d">Reversement transferred</h2>
<p>Dear {{user_name}},</p>
<p>The Treasury transferred <strong>{{amount}} XAF</strong> (batch {{reference}}, {{period}}) to account {{account}} of {{beneficiary}}.</p>
<p>Transfer reference: {{transfer_reference}} — value date {{value_date}}.</p>
<p>Confirm receipt in Facil &gt; Treasury &gt; Reversements.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automated message. Do not reply.</p>
</div>'
),
(
    'reversement_overdue',
    'Reversión aprobada sin ejecutar', 'Reversement approuvé non exécuté', 'Approved reversement not executed',
    'Reversión {{reference}} pendiente de ejecución', 'Reversement {{reference}} en attente d''exécution',
    'Reversement {{reference}} awaiting execution',
    'Un lote aprobado supera el plazo de ejecución.', 'Un lot approuvé dépasse le délai d''exécution.',
    'An approved batch exceeds the execution deadline.',
    '["user_name", "reference", "beneficiary", "amount", "days"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Reversión pendiente de ejecución</h2>
<p>Estimado/a {{user_name}},</p>
<p>El lote <strong>{{reference}}</strong> ({{beneficiary}}, {{amount}} XAF) está aprobado desde hace {{days}} días y no se ha transferido.</p>
<p>Facil &gt; Tesorería &gt; Reversiones.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Reversement en attente d''exécution</h2>
<p>Bonjour {{user_name}},</p>
<p>Le lot <strong>{{reference}}</strong> ({{beneficiary}}, {{amount}} XAF) est approuvé depuis {{days}} jours et n''a pas été viré.</p>
<p>Facil &gt; Trésorerie &gt; Reversements.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Message automatique. Merci de ne pas répondre.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Reversement awaiting execution</h2>
<p>Dear {{user_name}},</p>
<p>Batch <strong>{{reference}}</strong> ({{beneficiary}}, {{amount}} XAF) has been approved for {{days}} days and was not transferred.</p>
<p>Facil &gt; Treasury &gt; Reversements.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automated message. Do not reply.</p>
</div>'
)
) AS v(code, n_es, n_fr, n_en, s_es, s_fr, s_en, d_es, d_fr, d_en, vars, h_es, h_fr, h_en)
WHERE NOT EXISTS (SELECT 1 FROM email_templates t WHERE t.template_code = v.code);

-- ---------------------------------------------------------------------------
-- F3.2 — batch electronic payments: merchant reference sent to the provider
-- for the whole batch (one provider call per batch, distinct from the
-- provider's own gateway_transaction_id). Must exist before the new code.
-- ---------------------------------------------------------------------------
ALTER TABLE batch_requests ADD COLUMN IF NOT EXISTS gateway_reference varchar(64);
CREATE UNIQUE INDEX IF NOT EXISTS idx_batch_gateway_reference
    ON batch_requests (gateway_reference) WHERE gateway_reference IS NOT NULL;

-- A second successful transaction for an already paid batch is reviewed
-- (refund decision), never ignored: new review reason.
ALTER TABLE payment_gateway_events DROP CONSTRAINT IF EXISTS pge_review_reason_check;
ALTER TABLE payment_gateway_events ADD CONSTRAINT pge_review_reason_check CHECK (
    review_reason IS NULL OR review_reason IN (
        'amount_mismatch', 'currency_mismatch', 'non_integer_amount',
        'amount_missing', 'late_payment', 'unmatched', 'duplicate_payment'));

COMMIT;
