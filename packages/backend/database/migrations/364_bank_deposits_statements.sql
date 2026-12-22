-- 364 — F4: cash bank deposits, bank statements (MT940 / CAMT.053),
-- reconciliation; cheques excluded for new payments.
--
-- Decisions validated 2026-12-21 (.claude/plans/F4_DEPOTS_RELEVES_2026-12-21.md):
-- D1. Cheques are excluded for every licence and service. The enum value
--     stays (history, reports); the method configuration is deactivated.
-- D2. A deposit groups BOOKED cash sessions (counted by a supervisor) of one
--     entity into one bank deposit to a collection account of that entity
--     (TESORO's when the entity has none). Prepared by the site supervisor
--     and/or the cashier; MOCK accounts are refused in production (service).
-- D3. prepared → in_transit (slip number + date + scanned slip) → confirmed,
--     by a statement line of the same amount OR manually by a person who
--     neither prepared nor carried it; a different amount → discrepancy,
--     resolved by a treasury reconciler. Cancel up to in_transit.
--     On confirmation the payments of the sessions become 'deposited'.
-- D4. Statements: MT940 and CAMT.053 only (no CSV until real samples).
--     Balance check, file hash unique, a line is never imported twice.
-- D5. Reconciliation: automatic (deposit / gateway notification /
--     executed reversement), otherwise a manual queue where every action
--     is justified. A matched line is never unmatched (dispute instead).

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
        RAISE EXCEPTION 'Migration 364: no active admin account to attribute the audit trail to';
    END IF;
    PERFORM set_config('app.current_user_id', v_actor::text, true);
END $$;

-- ------------------------------------------------------------ 0 cheques (D1)
UPDATE payment_method_configurations SET is_active = false, updated_at = now()
WHERE code = 'check' AND is_active;

-- ------------------------------------------------------------ 1 accounting status
ALTER TABLE service_payments DROP CONSTRAINT IF EXISTS service_payments_accounting_status_check;
DO $$
DECLARE c record;
BEGIN
    -- Whatever its historical name, drop the CHECK on accounting_status.
    FOR c IN SELECT conname FROM pg_constraint
             WHERE conrelid = 'service_payments'::regclass AND contype = 'c'
               AND pg_get_constraintdef(oid) ILIKE '%accounting_status%'
    LOOP
        EXECUTE format('ALTER TABLE service_payments DROP CONSTRAINT %I', c.conname);
    END LOOP;
END $$;
ALTER TABLE service_payments ADD CONSTRAINT service_payments_accounting_status_check CHECK (
    accounting_status IS NULL OR accounting_status IN
        ('pending_remittance', 'remitted', 'booked', 'deposited', 'reversed'));

-- ------------------------------------------------------------ 2 deposits (D2, D3)
CREATE TABLE IF NOT EXISTS bank_deposits (
    id                      uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    reference               varchar(40)  NOT NULL UNIQUE,
    entity_code             varchar(50)  NOT NULL REFERENCES entities(code),
    destination_account_id  uuid         NOT NULL REFERENCES entity_bank_accounts(id),
    status                  varchar(12)  NOT NULL DEFAULT 'prepared',
    currency                varchar(3)   NOT NULL DEFAULT 'XAF',
    expected_amount         numeric(15,2) NOT NULL,
    confirmed_amount        numeric(15,2),
    sessions_count          integer      NOT NULL DEFAULT 0,
    slip_number             varchar(64),
    slip_date               date,
    slip_file_path          text,
    slip_sha256             char(64),
    carried_by              uuid REFERENCES users(id),
    prepared_by             uuid NOT NULL REFERENCES users(id),
    prepared_at             timestamptz NOT NULL DEFAULT now(),
    sent_by                 uuid REFERENCES users(id),
    sent_at                 timestamptz,
    confirmation_mode       varchar(10),
    statement_line_id       uuid,
    confirmed_by            uuid REFERENCES users(id),
    confirmed_at            timestamptz,
    confirmation_note       text,
    resolved_by             uuid REFERENCES users(id),
    resolved_at             timestamptz,
    resolution_note         text,
    cancelled_by            uuid REFERENCES users(id),
    cancelled_at            timestamptz,
    cancel_reason           text,
    notes                   text,
    created_at              timestamptz NOT NULL DEFAULT now(),
    updated_at              timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT bd_status CHECK (status IN
        ('prepared', 'in_transit', 'confirmed', 'discrepancy', 'cancelled')),
    CONSTRAINT bd_currency CHECK (currency = 'XAF'),
    CONSTRAINT bd_amount CHECK (expected_amount > 0),
    CONSTRAINT bd_sent CHECK (status = 'prepared' OR status = 'cancelled'
        OR (slip_number IS NOT NULL AND slip_date IS NOT NULL AND slip_file_path IS NOT NULL
            AND sent_at IS NOT NULL)),
    CONSTRAINT bd_confirmed CHECK (status NOT IN ('confirmed', 'discrepancy')
        OR (confirmation_mode IS NOT NULL AND confirmed_amount IS NOT NULL AND confirmed_at IS NOT NULL)),
    CONSTRAINT bd_mode CHECK (confirmation_mode IS NULL OR confirmation_mode IN ('statement', 'manual')),
    -- Four eyes: a manual confirmation is never made by a cash handler
    -- (preparer, carrier, sender).
    CONSTRAINT bd_four_eyes CHECK (confirmation_mode IS DISTINCT FROM 'manual'
        OR (confirmed_by IS NOT NULL AND confirmed_by <> prepared_by
            AND confirmed_by IS DISTINCT FROM carried_by
            AND confirmed_by IS DISTINCT FROM sent_by)),
    -- A statement match made by a person must also come from a third party.
    CONSTRAINT bd_four_eyes_statement CHECK (confirmation_mode IS DISTINCT FROM 'statement'
        OR confirmed_by IS NULL
        OR (confirmed_by <> prepared_by AND confirmed_by IS DISTINCT FROM carried_by
            AND confirmed_by IS DISTINCT FROM sent_by)),
    CONSTRAINT bd_statement CHECK (confirmation_mode IS DISTINCT FROM 'statement'
        OR statement_line_id IS NOT NULL),
    CONSTRAINT bd_resolved CHECK (resolved_at IS NULL
        OR (resolved_by IS NOT NULL AND length(btrim(coalesce(resolution_note, ''))) >= 10
            AND resolved_by <> prepared_by AND resolved_by IS DISTINCT FROM carried_by
            AND resolved_by IS DISTINCT FROM sent_by)),
    CONSTRAINT bd_cancelled CHECK (status <> 'cancelled'
        OR (cancelled_by IS NOT NULL AND length(btrim(coalesce(cancel_reason, ''))) >= 10))
);
CREATE INDEX IF NOT EXISTS idx_bd_entity_status ON bank_deposits (entity_code, status);
CREATE INDEX IF NOT EXISTS idx_bd_account_transit ON bank_deposits (destination_account_id)
    WHERE status = 'in_transit';

CREATE TABLE IF NOT EXISTS bank_deposit_sessions (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    deposit_id   uuid NOT NULL REFERENCES bank_deposits(id) ON DELETE CASCADE,
    session_id   uuid NOT NULL REFERENCES cash_sessions(id),
    amount       numeric(15,2) NOT NULL,
    line_status  varchar(10) NOT NULL DEFAULT 'active',
    created_at   timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT bds_status CHECK (line_status IN ('active', 'released')),
    CONSTRAINT bds_amount CHECK (amount >= 0)
);
-- A booked session is in at most ONE live deposit.
CREATE UNIQUE INDEX IF NOT EXISTS uq_bds_active_session
    ON bank_deposit_sessions (session_id) WHERE line_status = 'active';
CREATE INDEX IF NOT EXISTS idx_bds_deposit ON bank_deposit_sessions (deposit_id);

-- ------------------------------------------------------------ 3 statements (D4)
CREATE TABLE IF NOT EXISTS bank_statements (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id       uuid NOT NULL REFERENCES entity_bank_accounts(id),
    format           varchar(10) NOT NULL,
    statement_ref    varchar(128) NOT NULL,
    currency         varchar(3)  NOT NULL,
    opening_balance  numeric(17,2) NOT NULL,
    opening_date     date NOT NULL,
    closing_balance  numeric(17,2) NOT NULL,
    closing_date     date NOT NULL,
    lines_count      integer NOT NULL DEFAULT 0,
    continuity_ok    boolean,
    file_sha256      char(64) NOT NULL,
    file_path        text,
    imported_by      uuid NOT NULL REFERENCES users(id),
    imported_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT bs_format CHECK (format IN ('mt940', 'camt053')),
    CONSTRAINT bs_dates CHECK (closing_date >= opening_date),
    CONSTRAINT bs_unique UNIQUE (account_id, statement_ref, opening_date, closing_date)
);
-- One file may hold several statements: the hash is unique per statement ref.
CREATE UNIQUE INDEX IF NOT EXISTS uq_bs_file_statement ON bank_statements (file_sha256, statement_ref);
CREATE INDEX IF NOT EXISTS idx_bs_account_date ON bank_statements (account_id, closing_date DESC);

CREATE TABLE IF NOT EXISTS bank_statement_lines (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    statement_id          uuid NOT NULL REFERENCES bank_statements(id) ON DELETE CASCADE,
    account_id            uuid NOT NULL REFERENCES entity_bank_accounts(id),
    sequence              integer NOT NULL,
    value_date            date NOT NULL,
    booking_date          date,
    amount                numeric(17,2) NOT NULL,
    currency              varchar(3) NOT NULL,
    bank_reference        varchar(128),
    customer_reference    varchar(128),
    description           text NOT NULL DEFAULT '',
    transaction_code      varchar(64),
    match_status          varchar(10) NOT NULL DEFAULT 'unmatched',
    match_type            varchar(12),
    deposit_id            uuid REFERENCES bank_deposits(id),
    bank_transaction_id   uuid REFERENCES bank_transactions(id),
    reversement_batch_id  uuid REFERENCES reversement_batches(id),
    matched_by            uuid REFERENCES users(id),   -- NULL = automatic
    matched_at            timestamptz,
    note                  text,
    raw                   jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at            timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT bsl_amount CHECK (amount <> 0),
    CONSTRAINT bsl_status CHECK (match_status IN ('unmatched', 'matched', 'ignored', 'disputed')),
    CONSTRAINT bsl_type CHECK (
        (match_status = 'matched') = (match_type IS NOT NULL)
        AND (match_type IS NULL OR match_type IN ('deposit', 'gateway', 'reversement'))),
    CONSTRAINT bsl_target CHECK (
        (match_type IS DISTINCT FROM 'deposit' OR (deposit_id IS NOT NULL AND amount > 0))
        AND (match_type IS DISTINCT FROM 'gateway' OR (bank_transaction_id IS NOT NULL AND amount > 0))
        AND (match_type IS DISTINCT FROM 'reversement' OR (reversement_batch_id IS NOT NULL AND amount < 0))),
    CONSTRAINT bsl_justified CHECK (match_status NOT IN ('ignored', 'disputed')
        OR (matched_by IS NOT NULL AND length(btrim(coalesce(note, ''))) >= 10)),
    CONSTRAINT bsl_seq UNIQUE (statement_id, sequence)
);
-- A bank movement is imported once, whatever the statement carrying it.
CREATE UNIQUE INDEX IF NOT EXISTS uq_bsl_movement
    ON bank_statement_lines (account_id, bank_reference, value_date, amount)
    WHERE bank_reference IS NOT NULL;
-- One target is reconciled by one line.
CREATE UNIQUE INDEX IF NOT EXISTS uq_bsl_deposit ON bank_statement_lines (deposit_id)
    WHERE match_status = 'matched' AND deposit_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_bsl_bank_tx ON bank_statement_lines (bank_transaction_id)
    WHERE match_status = 'matched' AND bank_transaction_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_bsl_reversement ON bank_statement_lines (reversement_batch_id)
    WHERE match_status = 'matched' AND reversement_batch_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_bsl_queue ON bank_statement_lines (account_id, value_date)
    WHERE match_status = 'unmatched';

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'bd_statement_line_fk') THEN
        ALTER TABLE bank_deposits ADD CONSTRAINT bd_statement_line_fk
            FOREIGN KEY (statement_line_id) REFERENCES bank_statement_lines(id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS bank_deposit_events (
    id          bigserial PRIMARY KEY,
    deposit_id  uuid NOT NULL REFERENCES bank_deposits(id) ON DELETE CASCADE,
    action      varchar(30) NOT NULL,
    from_status varchar(12),
    to_status   varchar(12),
    actor_id    uuid REFERENCES users(id),
    details     jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_bde_deposit ON bank_deposit_events (deposit_id, created_at);

-- One escalation per kind / scope / day (alerts on things that are not a
-- single row yet, e.g. booked cash not in any deposit).
CREATE TABLE IF NOT EXISTS treasury_alert_log (
    kind        varchar(40) NOT NULL,
    scope       varchar(80) NOT NULL,
    alert_date  date NOT NULL,
    sent_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, scope, alert_date)
);

-- ------------------------------------------------------------ 4 rules
INSERT INTO system_rules (rule_code, rule_category, name_es, name_fr, name_en,
                          description, rule_value, value_type)
SELECT v.code, 'workflow', v.es, v.fr, v.en, v.descr, v.val::jsonb, 'number'
FROM (VALUES
    ('DEPOSIT_MAX_BUSINESS_DAYS',
     'Plazo de depósito del efectivo (días hábiles)', 'Délai de dépôt du cash (jours ouvrés)',
     'Cash deposit deadline (business days)',
     'Booked cash not in a deposit after this number of business days is escalated.', '2'),
    ('DEPOSIT_CONFIRM_DAYS',
     'Plazo de confirmación de depósitos (días)', 'Délai de confirmation des dépôts (jours)',
     'Deposit confirmation deadline (days)',
     'A deposit in transit not confirmed by a statement after this number of days is escalated.', '5'),
    ('DEPOSIT_MATCH_WINDOW_DAYS',
     'Ventana de conciliación de depósitos (días)', 'Fenêtre de rapprochement des dépôts (jours)',
     'Deposit matching window (days)',
     'A statement credit matches a deposit whose slip date is at most this number of days '
     'before (or 1 day after) its value date.', '4'),
    ('RECONCILIATION_MAX_DAYS',
     'Plazo de conciliación de extractos (días)', 'Délai de rapprochement des relevés (jours)',
     'Statement reconciliation deadline (days)',
     'Statement lines left unmatched after this number of days are escalated.', '7')
) AS v(code, es, fr, en, descr, val)
WHERE NOT EXISTS (SELECT 1 FROM system_rules r WHERE r.rule_code = v.code);

-- ------------------------------------------------------------ 5 permissions
INSERT INTO permissions (name, resource, action, description, is_critical, module_name)
SELECT v.name, v.resource, v.action, v.descr, v.critical, 'treasury'
FROM (VALUES
    ('treasury.prepare_deposit', 'treasury', 'prepare_deposit',
     'Preparar y enviar depósitos bancarios del efectivo contado de su entidad', true),
    ('treasury.import_statement', 'treasury', 'import_statement',
     'Importar extractos bancarios (MT940 / CAMT.053)', true)
) AS v(name, resource, action, descr, critical)
WHERE NOT EXISTS (SELECT 1 FROM permissions p WHERE p.name = v.name);

-- Site supervisors (count the cash) and cashiers (hold the drawer).
INSERT INTO role_permissions (role_id, permission_id, granted)
SELECT DISTINCT rp.role_id, np.id, true
FROM role_permissions rp
JOIN permissions p ON p.id = rp.permission_id
                  AND p.name IN ('cash_remittance.validate', 'cash_session.manage')
CROSS JOIN (SELECT id FROM permissions WHERE name = 'treasury.prepare_deposit') np
WHERE rp.granted
  AND NOT EXISTS (SELECT 1 FROM role_permissions x
                  WHERE x.role_id = rp.role_id AND x.permission_id = np.id);

WITH wanted(role_code, perm_name) AS (
    VALUES ('supervisor_tesoro', 'treasury.import_statement'),
           ('super_admin', 'treasury.import_statement')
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
UPDATE roles r
SET menu_config = jsonb_set(r.menu_config, '{menus}', (
        SELECT jsonb_agg(
            CASE
              WHEN m->>'id' = 'cash'
                   AND NOT (m->'items' @> '[{"id":"deposits"}]'::jsonb)
              THEN jsonb_set(m, '{items}', (m->'items') || jsonb_build_array(jsonb_build_object(
                    'id', 'deposits', 'href', '/dashboard/agent/treasury/deposits',
                    'icon', 'Landmark', 'titleKey', 'treasury.nav.deposits',
                    'permission', 'treasury.prepare_deposit')))
              ELSE m END ORDER BY ord)
        FROM jsonb_array_elements(r.menu_config->'menus') WITH ORDINALITY AS t(m, ord)))
WHERE r.code IN ('supervisor_tesoro', 'supervisor_ayuntamiento', 'supervisor_camara',
                 'agent_tesoro', 'agent_ayuntamiento', 'agent_camara', 'agent_oms_polyvalent')
  AND r.menu_config ? 'menus';

UPDATE roles r
SET menu_config = jsonb_set(r.menu_config, '{menus}', (
        SELECT jsonb_agg(
            CASE
              WHEN m->>'id' = 'cash'
                   AND NOT (m->'items' @> '[{"id":"bank_reconciliation"}]'::jsonb)
              THEN jsonb_set(m, '{items}', (m->'items') || jsonb_build_array(jsonb_build_object(
                    'id', 'bank_reconciliation', 'href', '/dashboard/agent/treasury/bank-reconciliation',
                    'icon', 'FileSpreadsheet', 'titleKey', 'treasury.nav.bankReconciliation',
                    'permission', 'treasury.reconcile')))
              ELSE m END ORDER BY ord)
        FROM jsonb_array_elements(r.menu_config->'menus') WITH ORDINALITY AS t(m, ord)))
WHERE r.code IN ('supervisor_tesoro')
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
    'deposit_overdue',
    'Efectivo por depositar', 'Cash à déposer', 'Cash to deposit',
    'Efectivo de {{entity}} por depositar', 'Cash de {{entity}} à déposer', 'Cash of {{entity}} to deposit',
    'Efectivo contado no depositado en el banco dentro del plazo.',
    'Cash compté non déposé en banque dans le délai.',
    'Counted cash not deposited at the bank within the deadline.',
    '["user_name", "entity", "sessions", "amount", "days"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Efectivo por depositar</h2>
<p>Estimado/a {{user_name}},</p>
<p><strong>{{sessions}}</strong> caja(s) contada(s) de <strong>{{entity}}</strong> por <strong>{{amount}} XAF</strong> no se han depositado en el banco desde hace más de {{days}} días hábiles.</p>
<p>Facil &gt; Caja &gt; Depósitos.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Cash à déposer</h2>
<p>Bonjour {{user_name}},</p>
<p><strong>{{sessions}}</strong> caisse(s) comptée(s) de <strong>{{entity}}</strong> pour <strong>{{amount}} XAF</strong> n''ont pas été déposées en banque depuis plus de {{days}} jours ouvrés.</p>
<p>Facil &gt; Caisse &gt; Dépôts.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Message automatique. Merci de ne pas répondre.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Cash to deposit</h2>
<p>Dear {{user_name}},</p>
<p><strong>{{sessions}}</strong> counted cash session(s) of <strong>{{entity}}</strong> for <strong>{{amount}} XAF</strong> have not been deposited at the bank for more than {{days}} business days.</p>
<p>Facil &gt; Cash &gt; Deposits.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automated message. Do not reply.</p>
</div>'
),
(
    'deposit_discrepancy',
    'Depósito con diferencia', 'Dépôt en écart', 'Deposit discrepancy',
    'Depósito {{reference}} con diferencia', 'Dépôt {{reference}} en écart', 'Deposit {{reference}} discrepancy',
    'El importe abonado por el banco difiere del importe depositado.',
    'Le montant crédité par la banque diffère du montant déposé.',
    'The amount credited by the bank differs from the deposited amount.',
    '["user_name", "reference", "entity", "expected", "confirmed"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b91c1c">Depósito con diferencia</h2>
<p>Estimado/a {{user_name}},</p>
<p>El depósito <strong>{{reference}}</strong> de {{entity}} esperaba <strong>{{expected}} XAF</strong> y el banco abonó <strong>{{confirmed}} XAF</strong>. Debe resolverse con una justificación.</p>
<p>Facil &gt; Caja &gt; Conciliación bancaria.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b91c1c">Dépôt en écart</h2>
<p>Bonjour {{user_name}},</p>
<p>Le dépôt <strong>{{reference}}</strong> de {{entity}} attendait <strong>{{expected}} XAF</strong> et la banque a crédité <strong>{{confirmed}} XAF</strong>. Il doit être résolu avec une justification.</p>
<p>Facil &gt; Caisse &gt; Rapprochement bancaire.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Message automatique. Merci de ne pas répondre.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b91c1c">Deposit discrepancy</h2>
<p>Dear {{user_name}},</p>
<p>Deposit <strong>{{reference}}</strong> of {{entity}} expected <strong>{{expected}} XAF</strong> and the bank credited <strong>{{confirmed}} XAF</strong>. It must be resolved with a justification.</p>
<p>Facil &gt; Cash &gt; Bank reconciliation.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automated message. Do not reply.</p>
</div>'
),
(
    'reconciliation_backlog',
    'Conciliación bancaria pendiente', 'Rapprochement bancaire en attente', 'Bank reconciliation pending',
    'Conciliación bancaria: {{lines}} movimiento(s) pendiente(s)',
    'Rapprochement bancaire : {{lines}} mouvement(s) en attente',
    'Bank reconciliation: {{lines}} movement(s) pending',
    'Movimientos bancarios o depósitos sin conciliar fuera de plazo.',
    'Mouvements bancaires ou dépôts non rapprochés hors délai.',
    'Bank movements or deposits not reconciled within the deadline.',
    '["user_name", "lines", "deposits", "days"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Conciliación bancaria pendiente</h2>
<p>Estimado/a {{user_name}},</p>
<p><strong>{{lines}}</strong> movimiento(s) de extracto sin conciliar desde hace más de {{days}} días y <strong>{{deposits}}</strong> depósito(s) en tránsito sin confirmar.</p>
<p>Facil &gt; Caja &gt; Conciliación bancaria.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Rapprochement bancaire en attente</h2>
<p>Bonjour {{user_name}},</p>
<p><strong>{{lines}}</strong> mouvement(s) de relevé non rapproché(s) depuis plus de {{days}} jours et <strong>{{deposits}}</strong> dépôt(s) en transit non confirmé(s).</p>
<p>Facil &gt; Caisse &gt; Rapprochement bancaire.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Message automatique. Merci de ne pas répondre.</p>
</div>',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Bank reconciliation pending</h2>
<p>Dear {{user_name}},</p>
<p><strong>{{lines}}</strong> statement movement(s) unmatched for more than {{days}} days and <strong>{{deposits}}</strong> deposit(s) in transit not confirmed.</p>
<p>Facil &gt; Cash &gt; Bank reconciliation.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">This is an automated message. Do not reply.</p>
</div>'
)
) AS v(code, n_es, n_fr, n_en, s_es, s_fr, s_en, d_es, d_fr, d_en, vars, h_es, h_fr, h_en)
WHERE NOT EXISTS (SELECT 1 FROM email_templates t WHERE t.template_code = v.code);

COMMIT;
