-- ============================================================================
-- MIGRATION 347: licence — single payment + allocations, instalment plans
--                (phase L, steps L2 + L3 — 2026-12-18)
--
-- L2 — guichet unique:
--   A licence used to be paid with N service_payments (one per collecting
--   entity TESORO / AYUNTAMIENTO / CAMARA_COMERCIO). The citizen now pays
--   ONCE at the collector (TESORO by default, configurable through
--   fiscal_config_rules config_type='payment_collection'), and the payment is
--   split by BENEFICIARY in payment_allocations (one row per obligation).
--     * payment_allocations: who receives what, per payment / obligation,
--       basis of the reversements to AYUNTAMIENTO / CAMARA,
--     * license_obligations.amount_paid: cumulative amount received for the
--       obligation (an obligation becomes 'paid' only when fully covered),
--     * backfill from existing payments (bundle splits + field collections).
--
-- L3 — instalment plans:
--     * license_payment_plans (one ACTIVE plan per licence),
--     * license_payment_installments (tranches, paid in order),
--     * compliance events for the plan lifecycle.
--
-- The old payment_plans / payment_installments tables belong to the legacy
-- `payments` table and are NOT reused (no link to licences / obligations).
--
-- Idempotent: safe to run twice. Requires 346.
-- ============================================================================

BEGIN;

-- ------------------------------------------------ config: collector entity
ALTER TABLE fiscal_config_rules
    DROP CONSTRAINT IF EXISTS fiscal_config_rules_config_type_check;
ALTER TABLE fiscal_config_rules
    ADD CONSTRAINT fiscal_config_rules_config_type_check CHECK (config_type IN (
        'penalty', 'deadline', 'installment', 'processing_mode', 'payment_collection'
    ));

INSERT INTO fiscal_config_rules (config_type, is_enabled, config, name_es, description, effective_from)
SELECT 'payment_collection', true,
       '{"collector_entity_code": "TESORO", "installment_grace_days": 15, "reminder_days_before": 3}'::jsonb,
       'Ventanilla unica de cobro de licencias',
       'Entidad que cobra el pago unico de la licencia (reparto por beneficiario en payment_allocations), '
       'dias de gracia antes de declarar un plan de cuotas en impago y aviso previo al vencimiento.',
       DATE '2026-01-01'
WHERE NOT EXISTS (
    SELECT 1 FROM fiscal_config_rules
    WHERE config_type = 'payment_collection'
      AND bundle_id IS NULL AND fee_type IS NULL AND ministry_id IS NULL AND item_id IS NULL
);

-- ------------------------------------------------ obligations: amount_paid
ALTER TABLE license_obligations
    ADD COLUMN IF NOT EXISTS amount_paid numeric(18,2) NOT NULL DEFAULT 0;
ALTER TABLE license_obligations
    DROP CONSTRAINT IF EXISTS license_obligations_amount_paid_check;
ALTER TABLE license_obligations
    ADD CONSTRAINT license_obligations_amount_paid_check CHECK (amount_paid >= 0);

COMMENT ON COLUMN license_obligations.amount_paid IS
    'Cumulative amount received (principal + penalty) from applied payment_allocations. '
    'The obligation becomes paid only when amount_paid >= amount + penalty_amount.';

-- ------------------------------------------------ L3: instalment plans
CREATE TABLE IF NOT EXISTS license_payment_plans (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    license_id uuid NOT NULL REFERENCES commercial_licenses(id) ON DELETE CASCADE,
    installments_count integer NOT NULL CHECK (installments_count BETWEEN 2 AND 12),
    frequency varchar(20) NOT NULL
        CHECK (frequency IN ('weekly', 'biweekly', 'monthly', 'quarterly')),
    processing_mode varchar(20) NOT NULL
        CHECK (processing_mode IN ('per_line', 'consolidated')),
    total_amount numeric(18,2) NOT NULL CHECK (total_amount > 0),
    amount_paid numeric(18,2) NOT NULL DEFAULT 0 CHECK (amount_paid >= 0),
    obligation_ids uuid[] NOT NULL,
    status varchar(20) NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'completed', 'defaulted', 'cancelled')),
    first_due_date date NOT NULL,
    last_due_date date NOT NULL,
    created_by uuid REFERENCES users(id) ON DELETE SET NULL,
    cancelled_by uuid REFERENCES users(id) ON DELETE SET NULL,
    cancelled_at timestamptz,
    cancel_reason text,
    defaulted_at timestamptz,
    completed_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT NOW(),
    updated_at timestamptz NOT NULL DEFAULT NOW(),
    CHECK (last_due_date >= first_due_date),
    CHECK (cardinality(obligation_ids) > 0)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_license_payment_plans_one_active
    ON license_payment_plans (license_id) WHERE status = 'active';
CREATE INDEX IF NOT EXISTS idx_license_payment_plans_license
    ON license_payment_plans (license_id, created_at DESC);

COMMENT ON TABLE license_payment_plans IS
    'Instalment plan of a commercial licence (phase L3). Plan obligations are status=selected '
    'until fully covered by the tranches. One active plan per licence.';

CREATE TABLE IF NOT EXISTS license_payment_installments (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    plan_id uuid NOT NULL REFERENCES license_payment_plans(id) ON DELETE CASCADE,
    seq integer NOT NULL CHECK (seq BETWEEN 1 AND 12),
    due_date date NOT NULL,
    amount numeric(18,2) NOT NULL CHECK (amount > 0),
    status varchar(20) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'payment_pending', 'paid', 'overdue', 'cancelled')),
    payment_id uuid REFERENCES service_payments(id) ON DELETE SET NULL,
    paid_at timestamptz,
    reminder_sent_at timestamptz,
    overdue_notice_sent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT NOW(),
    updated_at timestamptz NOT NULL DEFAULT NOW(),
    UNIQUE (plan_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_license_payment_installments_due
    ON license_payment_installments (status, due_date)
    WHERE status IN ('pending', 'overdue');
CREATE INDEX IF NOT EXISTS idx_license_payment_installments_payment
    ON license_payment_installments (payment_id) WHERE payment_id IS NOT NULL;

DROP TRIGGER IF EXISTS set_updated_at_license_payment_plans ON license_payment_plans;
CREATE TRIGGER set_updated_at_license_payment_plans
    BEFORE UPDATE ON license_payment_plans
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();
DROP TRIGGER IF EXISTS set_updated_at_license_payment_installments ON license_payment_installments;
CREATE TRIGGER set_updated_at_license_payment_installments
    BEFORE UPDATE ON license_payment_installments
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column();

-- ------------------------------------------------ L2: payment allocations
CREATE TABLE IF NOT EXISTS payment_allocations (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    payment_id uuid NOT NULL REFERENCES service_payments(id) ON DELETE CASCADE,
    obligation_id uuid NOT NULL REFERENCES license_obligations(id),
    beneficiary_entity_code varchar(50) NOT NULL,
    ministry_id integer REFERENCES ministries(id),
    fiscal_service_id integer REFERENCES fiscal_services(id),
    amount numeric(18,2) NOT NULL CHECK (amount >= 0),
    penalty_amount numeric(18,2) NOT NULL DEFAULT 0 CHECK (penalty_amount >= 0),
    installment_id uuid REFERENCES license_payment_installments(id) ON DELETE SET NULL,
    -- Set once the payment completed and the amount was added to the
    -- obligation (idempotency of on_payment_completed: duplicate webhooks,
    -- double validation clicks).
    applied_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT NOW(),
    UNIQUE (payment_id, obligation_id)
);

CREATE INDEX IF NOT EXISTS idx_payment_allocations_obligation
    ON payment_allocations (obligation_id);
CREATE INDEX IF NOT EXISTS idx_payment_allocations_beneficiary
    ON payment_allocations (beneficiary_entity_code, created_at);
CREATE INDEX IF NOT EXISTS idx_payment_allocations_installment
    ON payment_allocations (installment_id) WHERE installment_id IS NOT NULL;

COMMENT ON TABLE payment_allocations IS
    'Split of ONE collected payment by beneficiary entity and obligation (guichet unique, phase L2). '
    'Basis of reversements: SUM(amount + penalty_amount) of completed payments per beneficiary.';

-- ------------------------------------------------ backfill allocations
-- Beneficiary = payment validator entity of the obligation fee_type
-- (v_obligation_routing), TESORO when unknown.
WITH fee_map AS (
    SELECT DISTINCT validates_fee_type AS fee_type, entity_code
    FROM v_obligation_routing
    WHERE routing_role = 'payment_validator'
), linked AS (
    -- bundle splits: obligation -> payment_id
    SELECT lo.payment_id, lo.id AS obligation_id
    FROM license_obligations lo
    JOIN service_payments sp ON sp.id = lo.payment_id
    UNION
    -- field collections: obligation ids recorded on the payment
    SELECT sp.id, x.oid::uuid
    FROM service_payments sp
    CROSS JOIN LATERAL jsonb_array_elements_text(
        CASE WHEN jsonb_typeof(sp.supporting_documents -> 'obligation_ids') = 'array'
             THEN sp.supporting_documents -> 'obligation_ids' ELSE '[]'::jsonb END
    ) AS x(oid)
    WHERE sp.collection_type = 'field'
      AND x.oid ~* '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
)
INSERT INTO payment_allocations (
    payment_id, obligation_id, beneficiary_entity_code, ministry_id,
    fiscal_service_id, amount, penalty_amount, applied_at, created_at
)
SELECT l.payment_id, lo.id,
       COALESCE(fm.entity_code, 'TESORO'),
       lo.ministry_id, lo.fiscal_service_id,
       lo.amount, lo.penalty_amount,
       CASE WHEN sp.workflow_status::text = 'completed'
            THEN COALESCE(sp.validated_at, sp.paid_at, sp.updated_at) END,
       sp.created_at
FROM linked l
JOIN license_obligations lo ON lo.id = l.obligation_id
JOIN service_payments sp ON sp.id = l.payment_id
LEFT JOIN fee_map fm ON fm.fee_type = lo.fee_type
ON CONFLICT (payment_id, obligation_id) DO NOTHING;

-- ------------------------------------------------ backfill amount_paid
UPDATE license_obligations
SET amount_paid = amount + penalty_amount
WHERE status IN ('paid', 'processing', 'completed')
  AND amount_paid = 0
  AND amount + penalty_amount > 0;

-- ------------------------------------------------ compliance events
ALTER TABLE license_compliance_events
    DROP CONSTRAINT IF EXISTS license_compliance_events_event_type_check;
ALTER TABLE license_compliance_events
    ADD CONSTRAINT license_compliance_events_event_type_check CHECK (event_type IN (
        'license_created', 'obligation_created', 'payment_initiated',
        'payment_validated', 'obligation_routed', 'agent_approved',
        'agent_rejected', 'document_issued', 'obligation_completed',
        'overdue_flagged', 'penalty_applied', 'reminder_sent',
        'license_completed', 'license_renewed', 'license_suspended',
        'config_changed', 'waived',
        'license_paid', 'payment_released',
        'installment_plan_created', 'installment_paid', 'installment_overdue',
        'installment_plan_completed', 'installment_plan_defaulted',
        'installment_plan_cancelled'
    ));

COMMIT;
