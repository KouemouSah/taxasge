-- ============================================================================
-- MIGRATION 355: Electronic payment hardening (phase F1).
-- Plan PAYMENTS_SCOPE_VERIFICATION_2026-12-17.
--
-- Before: a bank webhook completed the payment whatever its status (a
-- "failed" notification paid the citizen), never compared the amount or the
-- currency, deduplicated on (bank, reference) only (a "pending" then
-- "success" pair lost the success), read its HMAC secret from a plaintext
-- table column, and a payment cancelled by the abandoned-checkout job and
-- paid afterwards was silently lost.
--
--   payment_gateway_events : idempotency ledger of every gateway event
--       (webhook or status poll), UNIQUE (provider, provider_reference,
--       event_status). Holds the review queue: an event the system must not
--       apply alone (amount / currency mismatch, late payment, money without
--       a matching payment) is 'review' until a treasury reconciler resolves
--       it (apply / refund_required / link) with a justification.
--   service_payments.gateway_checked_at : last status poll — the 15-minute
--       sweep rotates through open electronic payments instead of polling
--       the same ones.
--   bank_configurations.webhook_secret : emptied — the only source of the
--       webhook secrets is Secret Manager (settings). The column is kept
--       (expand/contract) and no longer written by the API.
--   Notifications : e-mail template payment_review_required (treasury
--       supervisors).
--
-- bank_transactions keeps its meaning: money a bank reports as received
-- (succeeded events only), so the treasury reconciliation counters stay right.
-- Idempotent: safe to run twice.
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS payment_gateway_events (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    provider            varchar(32)  NOT NULL,
    provider_reference  varchar(128) NOT NULL,
    event_status        varchar(16)  NOT NULL,
    source              varchar(16)  NOT NULL,
    merchant_reference  varchar(128),
    service_payment_id  uuid REFERENCES service_payments(id),
    bank_transaction_id uuid REFERENCES bank_transactions(id),
    amount              numeric(18,2),
    currency            varchar(3),
    outcome             varchar(24)  NOT NULL DEFAULT 'received',
    detail              text,
    review_reason       varchar(32),
    resolution          varchar(24),
    resolution_note     text,
    resolved_by         uuid REFERENCES users(id),
    resolved_at         timestamptz,
    raw_data            jsonb,
    created_at          timestamptz  NOT NULL DEFAULT NOW(),
    updated_at          timestamptz  NOT NULL DEFAULT NOW(),
    CONSTRAINT pge_event_unique UNIQUE (provider, provider_reference, event_status),
    CONSTRAINT pge_status_check CHECK (event_status IN
        ('succeeded', 'failed', 'cancelled', 'pending', 'unknown')),
    CONSTRAINT pge_source_check CHECK (source IN ('webhook', 'poll')),
    CONSTRAINT pge_outcome_check CHECK (outcome IN
        ('received', 'completed', 'released', 'linked', 'batch_completed',
         'review', 'ignored')),
    CONSTRAINT pge_review_reason_check CHECK (review_reason IS NULL OR review_reason IN
        ('amount_mismatch', 'currency_mismatch', 'non_integer_amount',
         'amount_missing', 'late_payment', 'unmatched')),
    CONSTRAINT pge_resolution_check CHECK (resolution IS NULL OR resolution IN
        ('applied', 'refund_required', 'linked')),
    CONSTRAINT pge_review_pair_check CHECK ((outcome = 'review') = (review_reason IS NOT NULL)),
    CONSTRAINT pge_resolution_pair_check CHECK (
        (resolution IS NULL AND resolved_at IS NULL AND resolved_by IS NULL)
        OR (resolution IS NOT NULL AND resolved_at IS NOT NULL AND resolved_by IS NOT NULL
            AND length(btrim(coalesce(resolution_note, ''))) >= 10))
);

CREATE INDEX IF NOT EXISTS idx_pge_payment
    ON payment_gateway_events (service_payment_id) WHERE service_payment_id IS NOT NULL;
-- Review queue (open items, oldest first) — tiny partial index.
CREATE INDEX IF NOT EXISTS idx_pge_open_review
    ON payment_gateway_events (created_at) WHERE outcome = 'review' AND resolved_at IS NULL;

ALTER TABLE service_payments
    ADD COLUMN IF NOT EXISTS gateway_checked_at timestamptz;

-- Sweep: open electronic payments, least recently checked first.
CREATE INDEX IF NOT EXISTS idx_sp_gateway_open_sweep
    ON service_payments (gateway_checked_at NULLS FIRST, created_at)
    WHERE status IN ('pending', 'processing')
      AND payment_method NOT IN ('cash', 'check');

-- Single secret source: Secret Manager. Plaintext copies are removed.
UPDATE bank_configurations SET webhook_secret = NULL
WHERE webhook_secret IS NOT NULL;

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
    'payment_review_required',
    'Pago electrónico a revisar', 'Paiement électronique à vérifier',
    'Electronic payment to review',
    'Pago electrónico a revisar: {{payment_reference}}',
    'Paiement électronique à vérifier : {{payment_reference}}',
    'Electronic payment to review: {{payment_reference}}',
    'Un pago notificado por una pasarela no pudo aplicarse automáticamente.',
    'Un paiement notifié par une passerelle n''a pas pu être appliqué automatiquement.',
    'A payment reported by a gateway could not be applied automatically.',
    '["user_name", "payment_reference", "provider", "provider_reference", "amount", "currency", "expected_amount", "review_reason"]',
    '<div style="font-family:Arial,sans-serif;max-width:600px;margin:0 auto">
<h2 style="color:#b45309">Pago electrónico a revisar</h2>
<p>Estimado/a {{user_name}},</p>
<p>La pasarela <strong>{{provider}}</strong> notificó la operación {{provider_reference}} ({{amount}} {{currency}}) para el pago <strong>{{payment_reference}}</strong> (esperado: {{expected_amount}} XAF).</p>
<p>Motivo: <strong>{{review_reason}}</strong>. El pago no se aplicó automáticamente.</p>
<p>Resuélvalo en Facil, módulo Tesorería &gt; Conciliación &gt; Pagos a revisar.</p>
<p style="color:#4b5563;font-size:12px;margin-top:20px">Este mensaje es automático. No responda a este correo.</p>
</div>'
)
) AS v(code, n_es, n_fr, n_en, s_es, s_fr, s_en, d_es, d_fr, d_en, vars, html)
WHERE NOT EXISTS (SELECT 1 FROM email_templates t WHERE t.template_code = v.code);

COMMIT;
