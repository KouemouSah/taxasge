-- ============================================================================
-- MIGRATION 344: registry of verifiable documents (phase C — 2026-12-18)
--
-- Before: the QR of inspection reports, formal notices (mise en demeure),
-- seal notices and mission reports pointed to /verify/{type}/{id[:8]} — no
-- endpoint and no page existed, and 8 characters of the id cannot identify a
-- document: none of these QR codes could ever be verified. The inspection
-- export PDF signed a fingerprint that was never stored.
--
-- After: every such document gets a row here. Its QR carries the random
-- `code` plus an HMAC token of that code (verify_routes /document/{code}).
-- Inspection documents keep ONE stable code per (doc_type, source_id) so a
-- regenerated PDF keeps the same QR; the public page shows the LIVE state of
-- the source (seal lifted, notice settled). Exports are snapshots: one row per
-- export, `public_summary` holds the figures printed on the PDF.
-- Payment receipts keep their own registry (payment_receipts / REC numbers).
-- ============================================================================

BEGIN;

CREATE TABLE IF NOT EXISTS document_verifications (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    code            varchar(16) NOT NULL UNIQUE CHECK (code ~ '^[A-Z2-7]{12,16}$'),
    doc_type        varchar(32) NOT NULL CHECK (doc_type IN (
                        'inspection_report', 'mise_en_demeure', 'seal',
                        'mission_report', 'inspection_export')),
    source_id       uuid,
    entity_id       uuid REFERENCES entities(id) ON DELETE SET NULL,
    public_summary  jsonb NOT NULL DEFAULT '{}'::jsonb,
    issued_by       uuid REFERENCES users(id) ON DELETE SET NULL,
    issued_at       timestamptz NOT NULL DEFAULT now(),
    revoked_at      timestamptz,
    revoked_reason  text,
    CHECK (doc_type = 'inspection_export' OR source_id IS NOT NULL)
);

-- One stable code per inspection document (exports are per-issue snapshots).
CREATE UNIQUE INDEX IF NOT EXISTS uq_document_verifications_source
    ON document_verifications (doc_type, source_id)
    WHERE doc_type <> 'inspection_export';

CREATE INDEX IF NOT EXISTS idx_document_verifications_entity
    ON document_verifications (entity_id, issued_at DESC);

COMMENT ON TABLE document_verifications IS
    'Verifiable non-receipt documents (inspection report, mise en demeure, seal, mission report, inspection export). QR = /verify/document/{code}?t=HMAC(code). See app/modules/shared/services/document_registry.py.';

COMMIT;
