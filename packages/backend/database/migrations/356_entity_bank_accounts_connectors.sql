-- Migration 356: entity bank accounts, collection routing, payment provider
-- profiles (phases F2 + F6, decisions validated 2026-12-19).
--
-- 1. entity_bank_accounts — accounts owned by an entity (Treasury, municipal,
--    chamber...). Purpose flags: accepts_collection (citizens pay into it)
--    and accepts_reversement (the Treasury transfers collected shares into
--    it). MOCK accounts (number prefixed 'MOCK-') stand in for the accounts
--    AYUNTAMIENTO / CAMARA_COMERCIO have not provided yet: is_mock is tied to
--    the prefix by a CHECK so a mock can never pass as a real account. The
--    application forces mocks inactive at startup in production and never
--    prints a mock on a citizen document.
-- 2. The 5 Treasury accounts of bank_configurations become real
--    entity_bank_accounts rows (bank_configurations keeps the gateway
--    technical config). Data fixes in bank_configurations:
--      - two primaries (BANGE and ECOBANK) for the same methods: the
--        registry treats BANGE as the default gateway, ECOBANK loses the flag;
--      - an e-mail address stored in api_endpoint (BANGE, CCEIBANK): moved to
--        a new contact_email column, api_endpoint cleared.
-- 3. collection_routing — per entity and channel (counter | bank_transfer |
--    electronic): treasury_collects (default, no row) | entity_collects.
-- 4. service_payments.collector_entity_code / collection_account_id /
--    collection_mode, frozen by a trigger (single place for the 5 insert
--    paths). A licence single payment (BUNDLE_PAYMENT) keeps the L2 collector
--    (its entity_code); entity_collects only applies to an entity's own
--    payments. Recomputed while the payment is unpaid, frozen once paid.
-- 5. payment_providers — provider profiles (no secret values: secret names
--    only), validated by the application schema.
-- 6. Menus (supervisor_tesoro): review queue, collection accounts, providers.
-- Idempotent.
BEGIN;

-- ---------------------------------------------------------------- 1 accounts
CREATE TABLE IF NOT EXISTS entity_bank_accounts (
    id                       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entity_code              varchar(50)  NOT NULL REFERENCES entities(code),
    bank_code                varchar(20)  NOT NULL
        CHECK (bank_code IN ('BANGE', 'CCEIBANK', 'SGBGE', 'ECOBANK', 'BGFI')),
    label                    varchar(150) NOT NULL,
    account_number           varchar(64)  NOT NULL,
    iban                     varchar(64),
    currency                 varchar(3)   NOT NULL DEFAULT 'XAF' CHECK (currency = 'XAF'),
    accepts_collection       boolean      NOT NULL DEFAULT true,
    accepts_reversement      boolean      NOT NULL DEFAULT false,
    is_primary_collection    boolean      NOT NULL DEFAULT false,
    is_primary_reversement   boolean      NOT NULL DEFAULT false,
    is_mock                  boolean      NOT NULL DEFAULT false,
    is_active                boolean      NOT NULL DEFAULT true,
    notes                    text,
    created_by               uuid REFERENCES users(id),
    updated_by               uuid REFERENCES users(id),
    created_at               timestamptz  NOT NULL DEFAULT now(),
    updated_at               timestamptz  NOT NULL DEFAULT now(),
    CONSTRAINT eba_mock_prefix CHECK (is_mock = (account_number LIKE 'MOCK-%')),
    CONSTRAINT eba_purpose CHECK (accepts_collection OR accepts_reversement),
    CONSTRAINT eba_primary_collection CHECK (NOT is_primary_collection OR (accepts_collection AND is_active)),
    CONSTRAINT eba_primary_reversement CHECK (NOT is_primary_reversement OR (accepts_reversement AND is_active)),
    CONSTRAINT eba_unique_number UNIQUE (bank_code, account_number)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_eba_primary_collection
    ON entity_bank_accounts (entity_code) WHERE is_primary_collection;
CREATE UNIQUE INDEX IF NOT EXISTS uq_eba_primary_reversement
    ON entity_bank_accounts (entity_code) WHERE is_primary_reversement;
CREATE INDEX IF NOT EXISTS idx_eba_entity_active ON entity_bank_accounts (entity_code) WHERE is_active;

COMMENT ON TABLE entity_bank_accounts IS
  'Bank accounts per entity (F2). MOCK-* rows are placeholders: forced inactive in production, never printed on citizen documents.';

-- ------------------------------------------- 2 Treasury accounts + data fixes
ALTER TABLE bank_configurations ADD COLUMN IF NOT EXISTS contact_email varchar(255);

UPDATE bank_configurations
SET contact_email = COALESCE(contact_email, api_endpoint), api_endpoint = NULL, updated_at = now()
WHERE api_endpoint LIKE '%@%';

UPDATE bank_configurations SET is_primary = false, updated_at = now()
WHERE bank_code = 'ECOBANK' AND is_primary
  AND EXISTS (SELECT 1 FROM bank_configurations b WHERE b.bank_code = 'BANGE' AND b.is_primary);

INSERT INTO entity_bank_accounts (entity_code, bank_code, label, account_number,
                                  accepts_collection, accepts_reversement,
                                  is_primary_collection, is_mock, is_active, notes)
SELECT 'TESORO', bc.bank_code, 'Tesoro Público — ' || bc.bank_name, bc.treasury_account_number,
       true, false, bc.bank_code = 'BANGE', false, bc.is_active,
       'Migrated from bank_configurations (migration 356)'
FROM bank_configurations bc
WHERE bc.treasury_account_number IS NOT NULL AND bc.treasury_account_number <> ''
  AND bc.bank_code IN ('BANGE', 'CCEIBANK', 'SGBGE', 'ECOBANK', 'BGFI')
ON CONFLICT (bank_code, account_number) DO NOTHING;

-- MOCK accounts: AYUNTAMIENTO and CAMARA_COMERCIO x 5 banks (real accounts
-- not provided yet). Both purposes; BANGE is primary for both.
INSERT INTO entity_bank_accounts (entity_code, bank_code, label, account_number,
                                  accepts_collection, accepts_reversement,
                                  is_primary_collection, is_primary_reversement,
                                  is_mock, is_active, notes)
SELECT e.code, b.bank_code,
       e.name || ' — ' || b.bank_code || ' (FICTICIA)',
       'MOCK-' || CASE e.code WHEN 'AYUNTAMIENTO' THEN 'AYU' ELSE 'CAM' END || '-' || b.bank_code || '-0001',
       true, true, b.bank_code = 'BANGE', b.bank_code = 'BANGE', true, true,
       'Placeholder until the entity provides its real account (decision 2026-12-19)'
FROM entities e
CROSS JOIN (VALUES ('BANGE'), ('CCEIBANK'), ('SGBGE'), ('ECOBANK'), ('BGFI')) AS b(bank_code)
WHERE e.code IN ('AYUNTAMIENTO', 'CAMARA_COMERCIO')
  AND NOT EXISTS (SELECT 1 FROM entity_bank_accounts x
                  WHERE x.entity_code = e.code AND x.bank_code = b.bank_code)
ON CONFLICT (bank_code, account_number) DO NOTHING;

-- ------------------------------------------------------------ 3 routing
CREATE TABLE IF NOT EXISTS collection_routing (
    entity_code  varchar(50) NOT NULL REFERENCES entities(code),
    channel      varchar(20) NOT NULL CHECK (channel IN ('counter', 'bank_transfer', 'electronic')),
    mode         varchar(20) NOT NULL CHECK (mode IN ('treasury_collects', 'entity_collects')),
    updated_by   uuid REFERENCES users(id),
    updated_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (entity_code, channel)
);
COMMENT ON TABLE collection_routing IS
  'F2: who receives the money per entity and channel. No row = treasury_collects (current reality).';

-- ------------------------------------------------- 4 frozen collection target
ALTER TABLE service_payments
    ADD COLUMN IF NOT EXISTS collector_entity_code varchar(50),
    ADD COLUMN IF NOT EXISTS collection_account_id uuid REFERENCES entity_bank_accounts(id),
    ADD COLUMN IF NOT EXISTS collection_mode varchar(20);

CREATE OR REPLACE FUNCTION payment_collection_channel(p_method text)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
        WHEN p_method IN ('cash', 'check') THEN 'counter'
        WHEN p_method = 'bank_transfer' THEN 'bank_transfer'
        ELSE 'electronic'
    END
$$;

CREATE OR REPLACE FUNCTION default_payment_collector()
RETURNS text LANGUAGE sql STABLE AS $$
    SELECT COALESCE((
        SELECT upper(config->>'collector_entity_code')
        FROM fiscal_config_rules
        WHERE config_type = 'payment_collection' AND is_enabled AND bundle_id IS NULL
          AND (effective_from IS NULL OR effective_from <= current_date)
          AND (effective_to IS NULL OR effective_to >= current_date)
          AND config ? 'collector_entity_code'
        ORDER BY specificity DESC NULLS LAST, updated_at DESC
        LIMIT 1), 'TESORO')
$$;

-- Active collection account of an entity: real accounts first, then primary.
CREATE OR REPLACE FUNCTION entity_collection_account(p_entity text)
RETURNS uuid LANGUAGE sql STABLE AS $$
    SELECT id FROM entity_bank_accounts
    WHERE entity_code = p_entity AND accepts_collection AND is_active
    ORDER BY is_mock, is_primary_collection DESC, created_at
    LIMIT 1
$$;

CREATE OR REPLACE FUNCTION trg_service_payment_collection()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    v_entity    text := upper(NEW.entity_code);
    v_default   text;
    v_mode      text;
    v_collector text;
    v_licence   boolean := false;
BEGIN
    -- Frozen once paid (or once completed): history never moves.
    IF TG_OP = 'UPDATE' AND (OLD.paid_at IS NOT NULL OR OLD.status::text IN ('completed', 'refunded')) THEN
        NEW.collector_entity_code := OLD.collector_entity_code;
        NEW.collection_account_id := OLD.collection_account_id;
        NEW.collection_mode := OLD.collection_mode;
        RETURN NEW;
    END IF;

    v_default := default_payment_collector();
    IF NEW.service_request_id IS NOT NULL THEN
        SELECT sr.workflow_code = 'BUNDLE_PAYMENT' INTO v_licence
        FROM service_requests sr WHERE sr.id = NEW.service_request_id;
    END IF;

    IF v_entity IS NULL THEN
        v_collector := v_default;  v_mode := 'treasury_collects';
    ELSIF COALESCE(v_licence, false) OR v_entity = v_default THEN
        -- Licence single payment (L2 collector) or the Treasury itself.
        v_collector := v_entity;
        v_mode := CASE WHEN v_entity = v_default THEN 'treasury_collects' ELSE 'entity_collects' END;
    ELSE
        SELECT cr.mode INTO v_mode FROM collection_routing cr
        WHERE cr.entity_code = v_entity
          AND cr.channel = payment_collection_channel(NEW.payment_method::text);
        IF v_mode = 'entity_collects' AND entity_collection_account(v_entity) IS NOT NULL THEN
            v_collector := v_entity;
        ELSE
            v_mode := 'treasury_collects';  v_collector := v_default;
        END IF;
    END IF;

    NEW.collector_entity_code := v_collector;
    NEW.collection_mode := v_mode;
    NEW.collection_account_id := entity_collection_account(v_collector);
    RETURN NEW;
END
$$;

DROP TRIGGER IF EXISTS service_payment_collection ON service_payments;
CREATE TRIGGER service_payment_collection
    BEFORE INSERT OR UPDATE OF entity_code, payment_method, service_request_id ON service_payments
    FOR EACH ROW EXECUTE FUNCTION trg_service_payment_collection();

-- Backfill history with what actually happened: the entity recorded on the
-- payment (entity_code) is the one that collected it — the same reading the
-- L2 reversement report used. Account left NULL: none was recorded then.
-- Direct UPDATE of the new columns only: the trigger is not fired (it
-- listens to entity_code / payment_method / service_request_id).
UPDATE service_payments sp
SET collector_entity_code = COALESCE(upper(sp.entity_code), default_payment_collector()),
    collection_mode = CASE WHEN COALESCE(upper(sp.entity_code), default_payment_collector())
                                = default_payment_collector()
                           THEN 'treasury_collects' ELSE 'entity_collects' END
WHERE sp.collector_entity_code IS NULL;

CREATE INDEX IF NOT EXISTS idx_sp_collector ON service_payments (collector_entity_code);

-- ------------------------------------------------------------ 5 providers
CREATE TABLE IF NOT EXISTS payment_providers (
    code         varchar(30) PRIMARY KEY CHECK (code ~ '^[A-Z][A-Z0-9_]{1,29}$'),
    name         varchar(150) NOT NULL,
    profile      jsonb NOT NULL,
    updated_by   uuid REFERENCES users(id),
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE payment_providers IS
  'F6: provider profiles (config-driven connectors). Secret NAMES only (Secret Manager); validated by app schema ProviderProfile.';

INSERT INTO payment_providers (code, name, profile) VALUES
('BANGE', 'BANGE — Banco Nacional de Guinea Ecuatorial', jsonb_build_object(
    'integration', 'legacy_gateway', 'spec_status', 'assumed',
    'spec_note', 'No public API. Current connector format is assumed: do not enable before the signed specification is checked.',
    'enabled_environments', '[]'::jsonb,
    'capabilities', jsonb_build_object('initiate', true, 'status', true, 'refund', false, 'split', false, 'qr', false),
    'secrets', jsonb_build_object('api_key', 'BANGE_API_KEY', 'webhook', 'BANGE_WEBHOOK_SECRET'))),
('ECOBANK', 'Ecobank — Collection API', jsonb_build_object(
    'integration', 'legacy_gateway', 'spec_status', 'partial',
    'spec_note', 'Public developer portal (token + SHA-512 secureHash). Callback signature not documented: to request at signature.',
    'enabled_environments', '[]'::jsonb,
    'capabilities', jsonb_build_object('initiate', true, 'status', true, 'refund', false, 'split', false, 'qr', false),
    'secrets', jsonb_build_object('client_secret', 'ECOBANK_CLIENT_SECRET', 'webhook', 'ECOBANK_WEBHOOK_SECRET'))),
('ECOBANK_MPGS', 'Ecobank — Mastercard Gateway (cards)', jsonb_build_object(
    'integration', 'legacy_gateway', 'spec_status', 'documented',
    'spec_note', 'Public Mastercard Gateway docs (Hosted Checkout, webhook shared secret header). Availability in Equatorial Guinea to confirm.',
    'enabled_environments', '[]'::jsonb,
    'capabilities', jsonb_build_object('initiate', true, 'status', true, 'refund', false, 'split', false, 'qr', false),
    'secrets', jsonb_build_object('api_password', 'MPGS_API_PASSWORD', 'webhook', 'MPGS_WEBHOOK_SECRET'))),
('GIMACPAY', 'GIMACPAY — CEMAC interoperability', jsonb_build_object(
    'integration', 'config_driven', 'spec_status', 'awaiting_participant_spec',
    'spec_note', 'Specifications are given to participants only (via a sponsoring bank or a licensed aggregator). ISO 20022, CEMAC common QR.',
    'enabled_environments', '[]'::jsonb,
    'capabilities', jsonb_build_object('initiate', false, 'status', false, 'refund', false, 'split', false, 'qr', false),
    'secrets', '{}'::jsonb)),
('SIMULATOR', 'Signed payment simulator (non-production)', jsonb_build_object(
    'integration', 'simulator', 'spec_status', 'documented',
    'spec_note', 'Signed simulator for contract tests and staging demos. Refused in production.',
    'enabled_environments', '["development", "testing", "staging"]'::jsonb,
    'capabilities', jsonb_build_object('initiate', true, 'status', true, 'refund', true, 'split', false, 'qr', false),
    'secrets', jsonb_build_object('webhook', 'PAYMENT_SIMULATOR_SECRET')))
ON CONFLICT (code) DO NOTHING;

-- ------------------------------------------------------------ 6 menus
UPDATE roles r
SET menu_config = jsonb_set(r.menu_config, '{menus}', (
        SELECT jsonb_agg(
            CASE
              WHEN m->>'id' = 'payments'
                   AND NOT (m->'items' @> '[{"id":"gateway_review"}]'::jsonb)
              THEN jsonb_set(m, '{items}', (m->'items') || jsonb_build_array(jsonb_build_object(
                    'id', 'gateway_review', 'href', '/dashboard/agent/treasury/reconciliation/review',
                    'icon', 'ShieldAlert', 'titleKey', 'treasury.nav.gatewayReview',
                    'permission', 'treasury.view_reconciliation')))
              WHEN m->>'id' = 'settings'
                   AND NOT (m->'items' @> '[{"id":"collection_accounts"}]'::jsonb)
              THEN jsonb_set(m, '{items}', (m->'items') || jsonb_build_array(
                    jsonb_build_object(
                        'id', 'collection_accounts', 'href', '/dashboard/agent/treasury/settings/accounts',
                        'icon', 'Landmark', 'titleKey', 'treasury.nav.collectionAccounts',
                        'permission', 'treasury.manage_settings'),
                    jsonb_build_object(
                        'id', 'payment_providers', 'href', '/dashboard/agent/treasury/settings/providers',
                        'icon', 'PlugZap', 'titleKey', 'treasury.nav.paymentProviders',
                        'permission', 'webhook.view')))
              ELSE m END ORDER BY ord)
        FROM jsonb_array_elements(r.menu_config->'menus') WITH ORDINALITY AS t(m, ord)))
WHERE r.code = 'supervisor_tesoro' AND r.menu_config ? 'menus';

COMMIT;
