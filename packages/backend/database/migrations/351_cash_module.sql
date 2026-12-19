-- ============================================================================
-- MIGRATION 351: Cash module — sessions, payment ledger, counts, accounting
-- status (phase E1, plan PAYMENTS_SCOPE_VERIFICATION_2026-12-17)
--
-- State before this migration (taxasge-dev, verified 2026-12-19):
--   * No cash table at all (the "sessions" table is the JWT one).
--   * service_payments has no accounting state: a cash payment validated at
--     the counter, or collected in the field, is indistinguishable from one
--     whose cash was handed over and counted.
--   * Field cash is "reconciled" one click per payment, without a count.
--   * Volume: 6 office cash payments completed, 5 expired, 0 field payments.
--
-- Decisions (validated 2026-12-19):
--   1. Opening float optional, 0 by default, configurable per site.
--   2. Variance tolerance 0 XAF, any variance needs a justification.
--   3. Field cash counted by the supervisor of the inspector's entity site.
--   4. Cheques forbidden in the field; counted apart at the counter, in the
--      same session.
--   5. Bank deposit belongs to phase F: E stops at "booked".
--   6. Blocking after 24 h (counter) / 48 h (field) without remittance,
--      liftable by a supervisor.
--   7. One remittance a day + optional cash-held ceiling.
--
-- Model:
--   cash_sessions          : one drawer per agent and kind (counter|field);
--                            at most ONE open per (agent, kind).
--   cash_session_payments  : append-only ledger (collection / reversal
--                            lines). A link table rather than a column on
--                            service_payments: a reversal is a second line,
--                            never an UPDATE or DELETE of the first one, and
--                            the session totals are kept by trigger from the
--                            ledger, whatever path writes it.
--   cash_counts            : declared (agent) and counted (supervisor)
--                            billetage; a recount is a new count_no.
--   cash_block_lifts       : supervisor lifts of the remittance block
--                            (time-boxed, audited).
--   service_payments.accounting_status : pending_remittance → remitted →
--                            booked | reversed (NULL for non-cash payments).
--                            The citizen-facing finality is unchanged: the
--                            agent validation is the final payment.
--   system_rules           : CASH_* settings (see below).
--   permissions            : cash_session.manage, cash_remittance.validate,
--                            cash_report.view, cash_report.export.
--   document_verifications : doc_type 'cash_arqueo' (phase E4 PDF).
--
-- Backfill (assumed, no real count behind it):
--   * completed cash/cheque payments → historical sessions per agent and
--     day, status booked, accounting_status booked.
--   * field payments still field_collected → historical field session
--     per collector and day, status closed (awaiting remittance),
--     accounting_status pending_remittance.
--   Historical sessions never block an agent (see the service).
--
-- Lock order (100+ agents): cash_sessions FOR UPDATE → service_payments.
-- Idempotent: safe to run twice.
-- ============================================================================

BEGIN;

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
        RAISE EXCEPTION 'Migration 351: no active admin account to attribute the audit trail to';
    END IF;
    PERFORM set_config('app.current_user_id', v_actor::text, true);
END $$;

-- ------------------------------------------------------------ cash_sessions
CREATE TABLE IF NOT EXISTS cash_sessions (
    id                   uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_number       varchar(40) NOT NULL UNIQUE,
    agent_id             uuid NOT NULL REFERENCES users(id),
    agent_profile_id     uuid REFERENCES agent_profiles(id),
    entity_code          varchar(50) NOT NULL,
    treasury_location_id uuid REFERENCES entity_locations(id),
    kind                 varchar(10) NOT NULL,
    mission_id           uuid REFERENCES field_missions(id),
    business_date        date NOT NULL DEFAULT CURRENT_DATE,
    status               varchar(16) NOT NULL DEFAULT 'open',
    is_historical        boolean NOT NULL DEFAULT false,
    opening_float        numeric(18,2) NOT NULL DEFAULT 0,
    expected_cash        numeric(18,2) NOT NULL DEFAULT 0,
    expected_check       numeric(18,2) NOT NULL DEFAULT 0,
    check_count          integer NOT NULL DEFAULT 0,
    payments_count       integer NOT NULL DEFAULT 0,
    declared_cash        numeric(18,2),
    declared_check       numeric(18,2),
    counted_cash         numeric(18,2),
    counted_check        numeric(18,2),
    variance             numeric(18,2),
    opened_at            timestamptz NOT NULL DEFAULT NOW(),
    closed_at            timestamptz,
    closed_by            uuid REFERENCES users(id),
    remitted_at          timestamptz,
    remitted_to          uuid REFERENCES users(id),
    counted_at           timestamptz,
    counted_by           uuid REFERENCES users(id),
    booked_at            timestamptz,
    notes                text,
    client_key           varchar(64),
    created_at           timestamptz NOT NULL DEFAULT NOW(),
    updated_at           timestamptz NOT NULL DEFAULT NOW(),
    CONSTRAINT cash_sessions_kind_check CHECK (kind IN ('counter', 'field')),
    CONSTRAINT cash_sessions_status_check CHECK (status IN (
        'open', 'closed', 'remitted', 'counted', 'booked', 'discrepancy', 'cancelled'
    )),
    CONSTRAINT cash_sessions_mission_kind_check CHECK (kind = 'field' OR mission_id IS NULL),
    CONSTRAINT cash_sessions_float_check CHECK (opening_float >= 0),
    -- Segregation of duties: nobody counts their own drawer.
    CONSTRAINT cash_sessions_counter_not_agent CHECK (counted_by IS NULL OR counted_by <> agent_id)
);

COMMENT ON TABLE cash_sessions IS
    'Cash drawer of one agent (counter) or inspector (field). Totals are '
    'maintained from cash_session_payments by trigger. Phase E.';
COMMENT ON COLUMN cash_sessions.is_historical IS
    'Backfilled by migration 351 from payments validated before the cash '
    'module: no real count behind it; never blocks the agent.';

-- One open drawer per agent and kind (auto-open races end here).
CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_sessions_open
    ON cash_sessions (agent_id, kind) WHERE status = 'open';
CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_sessions_client_key
    ON cash_sessions (agent_id, client_key) WHERE client_key IS NOT NULL;
-- Blocking checks and the supervisor queue (unremitted / to count).
CREATE INDEX IF NOT EXISTS idx_cash_sessions_pending
    ON cash_sessions (agent_id, kind, opened_at)
    WHERE status IN ('open', 'closed', 'remitted', 'discrepancy');
CREATE INDEX IF NOT EXISTS idx_cash_sessions_site_date
    ON cash_sessions (entity_code, treasury_location_id, business_date);
CREATE INDEX IF NOT EXISTS idx_cash_sessions_mission
    ON cash_sessions (mission_id) WHERE mission_id IS NOT NULL;

-- ---------------------------------------------------- cash_session_payments
CREATE TABLE IF NOT EXISTS cash_session_payments (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id  uuid NOT NULL REFERENCES cash_sessions(id),
    payment_id  uuid NOT NULL REFERENCES service_payments(id),
    entry_type  varchar(12) NOT NULL,
    method      varchar(10) NOT NULL,
    amount      numeric(18,2) NOT NULL,
    reason      text,
    created_by  uuid REFERENCES users(id),
    created_at  timestamptz NOT NULL DEFAULT NOW(),
    CONSTRAINT cash_session_payments_entry_check CHECK (entry_type IN ('collection', 'reversal')),
    CONSTRAINT cash_session_payments_method_check CHECK (method IN ('cash', 'check')),
    CONSTRAINT cash_session_payments_sign_check CHECK (
        (entry_type = 'collection' AND amount >= 0)
        OR (entry_type = 'reversal' AND amount <= 0)
    ),
    -- A payment is collected once and reversed at most once.
    CONSTRAINT uq_cash_session_payments_entry UNIQUE (payment_id, entry_type)
);
CREATE INDEX IF NOT EXISTS idx_cash_session_payments_session
    ON cash_session_payments (session_id);

COMMENT ON TABLE cash_session_payments IS
    'Append-only cash ledger: a correction is a reversal line, never an '
    'UPDATE or DELETE (enforced by trigger). Phase E.';

-- Ledger → session totals (whatever path writes the ledger).
CREATE OR REPLACE FUNCTION cash_session_payments_apply() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    UPDATE cash_sessions
    SET expected_cash  = expected_cash  + CASE WHEN NEW.method = 'cash'  THEN NEW.amount ELSE 0 END,
        expected_check = expected_check + CASE WHEN NEW.method = 'check' THEN NEW.amount ELSE 0 END,
        check_count    = check_count + CASE WHEN NEW.method = 'check'
                                            THEN CASE WHEN NEW.entry_type = 'collection' THEN 1 ELSE -1 END
                                            ELSE 0 END,
        payments_count = payments_count + CASE WHEN NEW.entry_type = 'collection' THEN 1 ELSE -1 END,
        updated_at     = NOW()
    WHERE id = NEW.session_id;
    RETURN NEW;
END $$;

CREATE OR REPLACE FUNCTION cash_session_payments_immutable() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'cash_session_payments is append-only (use a reversal line)'
        USING ERRCODE = 'check_violation';
END $$;

DROP TRIGGER IF EXISTS trg_cash_session_payments_apply ON cash_session_payments;
CREATE TRIGGER trg_cash_session_payments_apply
    AFTER INSERT ON cash_session_payments
    FOR EACH ROW EXECUTE FUNCTION cash_session_payments_apply();

DROP TRIGGER IF EXISTS trg_cash_session_payments_immutable ON cash_session_payments;
CREATE TRIGGER trg_cash_session_payments_immutable
    BEFORE UPDATE OR DELETE ON cash_session_payments
    FOR EACH ROW EXECUTE FUNCTION cash_session_payments_immutable();

-- -------------------------------------------------------------- cash_counts
CREATE TABLE IF NOT EXISTS cash_counts (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id    uuid NOT NULL REFERENCES cash_sessions(id),
    count_no      integer NOT NULL DEFAULT 1,
    role          varchar(10) NOT NULL,
    counted_by    uuid NOT NULL REFERENCES users(id),
    denominations jsonb NOT NULL DEFAULT '{}'::jsonb,
    cash_total    numeric(18,2) NOT NULL DEFAULT 0,
    check_count   integer NOT NULL DEFAULT 0,
    check_total   numeric(18,2) NOT NULL DEFAULT 0,
    variance      numeric(18,2),
    justification text,
    client_key    varchar(64),
    created_at    timestamptz NOT NULL DEFAULT NOW(),
    CONSTRAINT cash_counts_role_check CHECK (role IN ('declared', 'counted')),
    CONSTRAINT cash_counts_totals_check CHECK (cash_total >= 0 AND check_total >= 0 AND check_count >= 0),
    CONSTRAINT uq_cash_counts_no UNIQUE (session_id, role, count_no)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_cash_counts_client_key
    ON cash_counts (counted_by, client_key) WHERE client_key IS NOT NULL;

-- --------------------------------------------------------- cash_block_lifts
CREATE TABLE IF NOT EXISTS cash_block_lifts (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    agent_id      uuid NOT NULL REFERENCES users(id),
    kind          varchar(10) NOT NULL,
    lifted_by     uuid NOT NULL REFERENCES users(id),
    reason        text NOT NULL,
    lifted_until  timestamptz NOT NULL,
    created_at    timestamptz NOT NULL DEFAULT NOW(),
    CONSTRAINT cash_block_lifts_kind_check CHECK (kind IN ('counter', 'field')),
    CONSTRAINT cash_block_lifts_not_self CHECK (lifted_by <> agent_id),
    CONSTRAINT cash_block_lifts_reason_check CHECK (length(btrim(reason)) >= 10)
);
CREATE INDEX IF NOT EXISTS idx_cash_block_lifts_active
    ON cash_block_lifts (agent_id, kind, lifted_until);

-- ---------------------------------------------- service_payments accounting
ALTER TABLE service_payments
    ADD COLUMN IF NOT EXISTS accounting_status varchar(20),
    ADD COLUMN IF NOT EXISTS booked_at timestamptz;

ALTER TABLE service_payments
    DROP CONSTRAINT IF EXISTS service_payments_accounting_status_check;
ALTER TABLE service_payments
    ADD CONSTRAINT service_payments_accounting_status_check CHECK (
        accounting_status IS NULL
        OR accounting_status IN ('pending_remittance', 'remitted', 'booked', 'reversed')
    );

COMMENT ON COLUMN service_payments.accounting_status IS
    'Cash/cheque only (NULL otherwise): pending_remittance at validation or '
    'field collection, remitted when handed over, booked when the supervisor '
    'counted it, reversed by a ledger reversal. Citizen finality unchanged.';

CREATE INDEX IF NOT EXISTS idx_service_payments_accounting_pending
    ON service_payments (accounting_status)
    WHERE accounting_status IN ('pending_remittance', 'remitted');

-- ------------------------------------------------------------- system_rules
INSERT INTO system_rules (rule_code, rule_category, name_es, name_fr, name_en,
                          description, rule_value, value_type)
SELECT v.code, 'compliance', v.es, v.fr, v.en, v.descr, v.val::jsonb, v.vtype
FROM (VALUES
    ('CASH_OPENING_FLOAT_XAF',
     'Fondo de caja de apertura (XAF)', 'Fonds de caisse d''ouverture (XAF)',
     'Opening cash float (XAF)',
     'Optional opening float: {"default": amount, "by_location": {entity_location_id: amount}}.',
     '{"default": 0, "by_location": {}}', 'json'),
    ('CASH_VARIANCE_TOLERANCE_XAF',
     'Tolerancia de diferencia de caja (XAF)', 'Tolérance d''écart de caisse (XAF)',
     'Cash variance tolerance (XAF)',
     'Absolute variance accepted without discrepancy. 0 = every variance needs a justification.',
     '0', 'number'),
    ('CASH_MAX_UNREMITTED_HOURS_COUNTER',
     'Bloqueo caja ventanilla sin remesa (horas)', 'Blocage caisse guichet sans remise (heures)',
     'Counter cash block without remittance (hours)',
     'An agent whose counter session is not remitted after this delay cannot take cash/cheques.',
     '24', 'number'),
    ('CASH_MAX_UNREMITTED_HOURS_FIELD',
     'Bloqueo caja terreno sin remesa (horas)', 'Blocage caisse terrain sans remise (heures)',
     'Field cash block without remittance (hours)',
     'An inspector whose field session is not remitted after this delay cannot collect cash.',
     '48', 'number'),
    ('CASH_MAX_HELD_XAF',
     'Tope de efectivo en poder del agente (XAF)', 'Plafond d''espèces détenues (XAF)',
     'Cash-held ceiling (XAF)',
     'Optional: cash held in open/closed sessions at or above it blocks new cash until remittance. 0 = disabled.',
     '0', 'number'),
    ('CASH_DENOMINATIONS_XAF',
     'Billetes y monedas XAF', 'Billets et pièces XAF', 'XAF notes and coins',
     'Denominations offered in the billetage. TO CONFIRM by the Treasury (not a regulatory reference).',
     '{"notes": [10000, 5000, 2000, 1000, 500], "coins": [500, 100, 50, 25, 10, 5, 2, 1]}', 'json'),
    ('CASH_BLOCK_LIFT_HOURS',
     'Duración del desbloqueo de caja (horas)', 'Durée de levée du blocage de caisse (heures)',
     'Cash block lift duration (hours)',
     'How long a supervisor lift of the remittance block lasts.',
     '4', 'number')
) AS v(code, es, fr, en, descr, val, vtype)
WHERE NOT EXISTS (SELECT 1 FROM system_rules s WHERE s.rule_code = v.code);

-- -------------------------------------------------------------- permissions
INSERT INTO permissions (name, resource, action, description, is_critical, module_name)
SELECT v.name, v.resource, v.action, v.descr, v.critical, 'treasury'
FROM (VALUES
    ('cash_session.manage', 'cash_session', 'manage',
     'Abrir, consultar y cerrar su propia caja (ventanilla o terreno)', false),
    ('cash_remittance.validate', 'cash_remittance', 'validate',
     'Recibir y contar remesas de caja, desbloquear agentes de su ámbito', true),
    ('cash_report.view', 'cash_report', 'view',
     'Ver arqueos, diario de caja y estadísticas de caja de su ámbito', false),
    ('cash_report.export', 'cash_report', 'export',
     'Exportar el diario de caja y los arqueos de su ámbito', false)
) AS v(name, resource, action, descr, critical)
WHERE NOT EXISTS (SELECT 1 FROM permissions p WHERE p.name = v.name);

WITH holders AS (
    SELECT DISTINCT r.code AS role_code, rp_perm.name AS source_perm
    FROM role_permissions rp
    JOIN roles r ON r.id = rp.role_id
    JOIN permissions rp_perm ON rp_perm.id = rp.permission_id
    WHERE rp.granted
      AND rp_perm.name IN ('treasury.validate_payment', 'inspection.collect_payment',
                           'inspection.reconcile_validate')
),
wanted(role_code, perm_name) AS (
    -- Whoever takes cash at a counter or in the field manages a drawer.
    SELECT role_code, 'cash_session.manage' FROM holders
    WHERE source_perm IN ('treasury.validate_payment', 'inspection.collect_payment')
    UNION
    -- Whoever reconciles today counts remittances tomorrow (+ treasury
    -- supervisors of the entities whose payments the Treasury collects).
    SELECT role_code, 'cash_remittance.validate' FROM holders
    WHERE source_perm = 'inspection.reconcile_validate'
    UNION
    SELECT code, 'cash_remittance.validate' FROM roles
    WHERE code IN ('supervisor_tesoro', 'supervisor_ayuntamiento', 'supervisor_camara', 'super_admin')
    UNION
    SELECT role_code, p.perm FROM holders
    CROSS JOIN (VALUES ('cash_report.view'), ('cash_report.export')) AS p(perm)
    WHERE source_perm = 'inspection.reconcile_validate'
    UNION
    SELECT r.code, p.perm FROM roles r
    CROSS JOIN (VALUES ('cash_report.view'), ('cash_report.export')) AS p(perm)
    WHERE r.code IN ('supervisor_tesoro', 'supervisor_ayuntamiento', 'supervisor_camara',
                     'admin', 'super_admin')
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

-- ------------------------------------------------------ document registry
ALTER TABLE document_verifications
    DROP CONSTRAINT IF EXISTS document_verifications_doc_type_check;
ALTER TABLE document_verifications
    ADD CONSTRAINT document_verifications_doc_type_check CHECK (doc_type IN (
        'inspection_report', 'mise_en_demeure', 'seal', 'mission_report',
        'inspection_export', 'payment_attestation', 'cash_arqueo'
    ));

-- ---------------------------------------------------------------- backfill
-- (a) Completed counter cash/cheque payments → historical booked sessions.
WITH src AS (
    SELECT sp.id, sp.payment_method::text AS method, sp.total_amount,
           ap.user_id AS agent_id, ap.id AS profile_id, sp.entity_code,
           sp.treasury_location_id,
           (sp.validated_at AT TIME ZONE 'Africa/Malabo')::date AS bday,
           sp.validated_at
    FROM service_payments sp
    JOIN agent_profiles ap ON ap.id = sp.validated_by_agent_id
    WHERE sp.payment_method::text IN ('cash', 'check')
      AND sp.workflow_status::text = 'completed'
      AND COALESCE(sp.collection_type, 'office') <> 'field'
      AND sp.validated_at IS NOT NULL
      AND NOT EXISTS (SELECT 1 FROM cash_session_payments l
                      WHERE l.payment_id = sp.id AND l.entry_type = 'collection')
),
grp AS (
    SELECT agent_id, entity_code, bday,
           (array_agg(profile_id))[1] AS profile_id,
           (array_agg(treasury_location_id) FILTER (WHERE treasury_location_id IS NOT NULL))[1] AS loc,
           MIN(validated_at) AS first_at, MAX(validated_at) AS last_at
    FROM src GROUP BY agent_id, entity_code, bday
)
INSERT INTO cash_sessions (session_number, agent_id, agent_profile_id, entity_code,
                           treasury_location_id, kind, business_date, status,
                           is_historical, opened_at, closed_at, remitted_at,
                           counted_at, booked_at, notes)
SELECT 'HIST-C-' || to_char(bday, 'YYYYMMDD') || '-'
           || upper(left(md5(agent_id::text || entity_code), 8)),
       agent_id, profile_id, entity_code, loc, 'counter', bday, 'booked',
       true, first_at, last_at, last_at, last_at, last_at,
       'Historical session (migration 351): no real count behind it.'
FROM grp
ON CONFLICT (session_number) DO NOTHING;

INSERT INTO cash_session_payments (session_id, payment_id, entry_type, method, amount, reason)
SELECT cs.id, sp.id, 'collection', sp.payment_method::text, sp.total_amount,
       'backfill 351'
FROM service_payments sp
JOIN agent_profiles ap ON ap.id = sp.validated_by_agent_id
JOIN cash_sessions cs
  ON cs.session_number = 'HIST-C-'
        || to_char((sp.validated_at AT TIME ZONE 'Africa/Malabo')::date, 'YYYYMMDD') || '-'
        || upper(left(md5(ap.user_id::text || sp.entity_code), 8))
WHERE sp.payment_method::text IN ('cash', 'check')
  AND sp.workflow_status::text = 'completed'
  AND COALESCE(sp.collection_type, 'office') <> 'field'
  AND sp.validated_at IS NOT NULL
ON CONFLICT (payment_id, entry_type) DO NOTHING;

-- (b) Field cash: reconciled (completed) → booked; still held → closed.
WITH src AS (
    SELECT sp.id, sp.collected_by AS agent_id, sp.entity_code, sp.workflow_status::text AS wf,
           (sp.created_at AT TIME ZONE 'Africa/Malabo')::date AS bday, sp.created_at,
           fi.mission_id
    FROM service_payments sp
    LEFT JOIN field_inspections fi ON fi.id = sp.field_inspection_id
    WHERE sp.collection_type = 'field'
      AND sp.payment_method::text = 'cash'
      AND sp.collected_by IS NOT NULL
      AND sp.workflow_status::text IN ('completed', 'field_collected')
      AND NOT EXISTS (SELECT 1 FROM cash_session_payments l
                      WHERE l.payment_id = sp.id AND l.entry_type = 'collection')
),
grp AS (
    SELECT agent_id, entity_code, bday, (wf = 'completed') AS done,
           MIN(created_at) AS first_at, MAX(created_at) AS last_at
    FROM src GROUP BY agent_id, entity_code, bday, (wf = 'completed')
)
INSERT INTO cash_sessions (session_number, agent_id, entity_code, kind, business_date,
                           status, is_historical, opened_at, closed_at,
                           remitted_at, counted_at, booked_at, notes)
SELECT 'HIST-F' || CASE WHEN done THEN 'B' ELSE 'P' END || '-' || to_char(bday, 'YYYYMMDD') || '-'
           || upper(left(md5(agent_id::text || entity_code), 8)),
       agent_id, entity_code, 'field', bday,
       CASE WHEN done THEN 'booked' ELSE 'closed' END,
       true, first_at, last_at,
       CASE WHEN done THEN last_at END, CASE WHEN done THEN last_at END,
       CASE WHEN done THEN last_at END,
       'Historical field session (migration 351): no real count behind it.'
FROM grp
ON CONFLICT (session_number) DO NOTHING;

INSERT INTO cash_session_payments (session_id, payment_id, entry_type, method, amount, reason)
SELECT cs.id, sp.id, 'collection', 'cash', sp.total_amount, 'backfill 351'
FROM service_payments sp
JOIN cash_sessions cs
  ON cs.session_number = 'HIST-F'
        || CASE WHEN sp.workflow_status::text = 'completed' THEN 'B' ELSE 'P' END || '-'
        || to_char((sp.created_at AT TIME ZONE 'Africa/Malabo')::date, 'YYYYMMDD') || '-'
        || upper(left(md5(sp.collected_by::text || sp.entity_code), 8))
WHERE sp.collection_type = 'field'
  AND sp.payment_method::text = 'cash'
  AND sp.collected_by IS NOT NULL
  AND sp.workflow_status::text IN ('completed', 'field_collected')
ON CONFLICT (payment_id, entry_type) DO NOTHING;

-- (c) Accounting status of every linked payment (only where still unset).
UPDATE service_payments sp
SET accounting_status = CASE WHEN cs.status = 'booked' THEN 'booked' ELSE 'pending_remittance' END,
    booked_at = CASE WHEN cs.status = 'booked' THEN COALESCE(sp.validated_at, cs.booked_at) END
FROM cash_session_payments l
JOIN cash_sessions cs ON cs.id = l.session_id
WHERE l.payment_id = sp.id
  AND l.entry_type = 'collection'
  AND sp.accounting_status IS NULL;

COMMIT;
