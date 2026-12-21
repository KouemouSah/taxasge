-- 362 — F6b: payment method → provider routing, mobile money providers
--
-- 1. service_payments remembers WHICH provider served it and with which
--    flow, so status polls, cancellation and the sweep always talk to the
--    provider that opened the payment — even after the routing changes.
-- 2. payment_method_routes: the routing that environment variables and a
--    hard-coded BANGE default used to decide. A method is offered to a
--    citizen only when one of its routed providers is READY in this
--    environment (profile enabled + secrets present).
-- 3. Muni Dinero and GETESA Money profiles: declared, NOT enabled
--    (awaiting_participant_spec — no guessed API format).
-- 4. bank_transactions accepts mobile money operators: money received on a
--    wallet must appear in the ledger like money received by a bank.

-- ------------------------------------------------------------ 1 payments
ALTER TABLE service_payments
    ADD COLUMN IF NOT EXISTS gateway_provider VARCHAR(30)
        REFERENCES payment_providers(code) ON UPDATE CASCADE,
    ADD COLUMN IF NOT EXISTS gateway_flow VARCHAR(20);

DO $$ BEGIN
    ALTER TABLE service_payments ADD CONSTRAINT service_payments_gateway_flow_check
        CHECK (gateway_flow IS NULL OR gateway_flow IN ('redirect', 'push_request', 'payer_initiated'));
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

COMMENT ON COLUMN service_payments.gateway_provider IS
    'payment_providers.code that served this electronic payment (NULL = manual or before F6b)';
COMMENT ON COLUMN service_payments.gateway_flow IS
    'redirect | push_request (approval on the phone) | payer_initiated (merchant code + reference)';

-- ------------------------------------------------------------ 2 routes
CREATE TABLE IF NOT EXISTS payment_method_routes (
    payment_method  payment_method_enum NOT NULL,
    provider_code   VARCHAR(30) NOT NULL REFERENCES payment_providers(code) ON UPDATE CASCADE,
    priority        SMALLINT NOT NULL DEFAULT 10 CHECK (priority BETWEEN 1 AND 999),
    is_active       BOOLEAN NOT NULL DEFAULT TRUE,
    updated_by      UUID REFERENCES users(id),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (payment_method, provider_code),
    CONSTRAINT payment_method_routes_electronic_check
        CHECK (payment_method NOT IN ('cash', 'check'))
);

COMMENT ON TABLE payment_method_routes IS
    'F6b — which providers serve an electronic payment method, by priority. '
    'Only READY providers (enabled here + secrets) are used or shown.';

-- ------------------------------------------------------------ 3 profiles
INSERT INTO payment_providers (code, name, profile) VALUES
('MUNI_DINERO', 'Muni Dinero — Muni S.A. mobile wallet', jsonb_build_object(
    'integration', 'config_driven', 'spec_status', 'awaiting_participant_spec',
    'spec_note', 'No public merchant API. Needed at signature: BEAC/COBAC licence evidence (EME or distributor of a licensed institution), merchant contract, API spec + sandbox, flow (push / payer-initiated / redirect), callback signature, statuses, limits, settlement to the Treasury account. The flow below is a placeholder until the spec is received.',
    'flow', 'push_request', 'push_timeout_seconds', 300,
    'enabled_environments', '[]'::jsonb,
    'capabilities', jsonb_build_object('initiate', false, 'status', false, 'refund', false, 'split', false, 'qr', false),
    'secrets', '{}'::jsonb)),
('GETESA_MONEY', 'GETESA Money — GETESA mobile wallet', jsonb_build_object(
    'integration', 'config_driven', 'spec_status', 'awaiting_participant_spec',
    'spec_note', 'Relaunch announced (Comviva platform), commercial launch not confirmed. Same checklist as Muni Dinero at signature. The flow below is a placeholder until the spec is received.',
    'flow', 'push_request', 'push_timeout_seconds', 300,
    'enabled_environments', '[]'::jsonb,
    'capabilities', jsonb_build_object('initiate', false, 'status', false, 'refund', false, 'split', false, 'qr', false),
    'secrets', '{}'::jsonb))
ON CONFLICT (code) DO NOTHING;

-- Existing profiles: their flow is explicit (bank checkout pages redirect).
UPDATE payment_providers
SET profile = profile || '{"flow": "redirect"}'::jsonb, updated_at = NOW()
WHERE code IN ('BANGE', 'ECOBANK', 'ECOBANK_MPGS', 'GIMACPAY', 'SIMULATOR')
  AND NOT (profile ? 'flow');

-- Routing that reproduces the decisions: cards through local acquirers
-- (MPGS, then Ecobank, then BANGE); mobile money through the wallets, then
-- GIMACPAY interoperability, then BANGE; the simulator last everywhere
-- (never ready in production).
INSERT INTO payment_method_routes (payment_method, provider_code, priority) VALUES
    ('card',          'ECOBANK_MPGS', 10),
    ('card',          'ECOBANK',      20),
    ('card',          'BANGE',        30),
    ('mobile_money',  'MUNI_DINERO',  10),
    ('mobile_money',  'GETESA_MONEY', 20),
    ('mobile_money',  'GIMACPAY',     30),
    ('mobile_money',  'BANGE',        40),
    ('bank_transfer', 'ECOBANK',      10),
    ('bank_transfer', 'BANGE',        20),
    ('card',          'SIMULATOR',    99),
    ('mobile_money',  'SIMULATOR',    99),
    ('bank_transfer', 'SIMULATOR',    99)
ON CONFLICT (payment_method, provider_code) DO NOTHING;

-- ------------------------------------------------------------ 4 ledger
ALTER TABLE bank_transactions DROP CONSTRAINT IF EXISTS bank_transactions_bank_code_check;
ALTER TABLE bank_transactions ADD CONSTRAINT bank_transactions_bank_code_check
    CHECK (bank_code IN ('BANGE', 'BGFI', 'CCEIBANK', 'SGBGE', 'ECOBANK',
                         'MUNI_DINERO', 'GETESA_MONEY', 'GIMACPAY'));

-- ------------------------------------------------------------ 5 index
-- The sweep and the status poll read open electronic payments by provider.
CREATE INDEX IF NOT EXISTS idx_service_payments_open_gateway
    ON service_payments (gateway_provider, created_at)
    WHERE status IN ('pending', 'processing') AND gateway_provider IS NOT NULL;
