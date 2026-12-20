-- =============================================================================
-- 358 — Field evidence (phase M3)
--
-- * companies: coordinates captured ON SITE at the first verified visit
--   (accuracy <= FIELD_GPS_MAX_ACCURACY_M), never overwritten silently; a
--   supervisor reset is audited. No external geocoding.
-- * field_inspections: device GPS time, server reception time, distance to
--   the company and an "off site" flag (> FIELD_OFFSITE_DISTANCE_M) reviewed
--   by a supervisor — never blocking.
-- * field_inspection_evidence: append-only ledger of photos and signature
--   files (server-side storage path, SHA-256 of the stored copy and of the
--   received bytes, sniffed MIME, EXIF time/GPS extracted then stripped).
--   Rows are never updated or deleted, only soft-deleted once (tamper
--   evidence).
-- * system_rules: FIELD_GPS_MAX_ACCURACY_M, FIELD_OFFSITE_DISTANCE_M,
--   FIELD_PHOTO_REQUIRED_RESULTS.
--
-- Idempotent.
-- =============================================================================

-- ------------------------------------------------------------- companies
ALTER TABLE companies ADD COLUMN IF NOT EXISTS latitude NUMERIC(9, 6);
ALTER TABLE companies ADD COLUMN IF NOT EXISTS longitude NUMERIC(9, 6);
ALTER TABLE companies ADD COLUMN IF NOT EXISTS geo_accuracy_m NUMERIC(7, 1);
ALTER TABLE companies ADD COLUMN IF NOT EXISTS geo_captured_at TIMESTAMPTZ;
ALTER TABLE companies ADD COLUMN IF NOT EXISTS geo_source VARCHAR(30);
ALTER TABLE companies ADD COLUMN IF NOT EXISTS geo_inspection_id UUID;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'companies_geo_coherent') THEN
        ALTER TABLE companies ADD CONSTRAINT companies_geo_coherent CHECK (
            (latitude IS NULL AND longitude IS NULL)
            OR (latitude BETWEEN -90 AND 90 AND longitude BETWEEN -180 AND 180
                AND geo_captured_at IS NOT NULL AND geo_source IS NOT NULL)
        );
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'companies_geo_source_check') THEN
        ALTER TABLE companies ADD CONSTRAINT companies_geo_source_check
            CHECK (geo_source IS NULL OR geo_source IN ('field_inspection'));
    END IF;
END $$;

-- ----------------------------------------------------- field_inspections
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS gps_captured_at TIMESTAMPTZ;
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS gps_received_at TIMESTAMPTZ;
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS distance_m NUMERIC(10, 1);
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS off_site BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS off_site_reviewed_at TIMESTAMPTZ;
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS off_site_reviewed_by UUID;
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS off_site_review_note TEXT;
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS signature_file_path TEXT;
ALTER TABLE field_inspections ADD COLUMN IF NOT EXISTS signature_sha256 VARCHAR(64);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'field_inspections_gps_range') THEN
        ALTER TABLE field_inspections ADD CONSTRAINT field_inspections_gps_range CHECK (
            (gps_latitude IS NULL OR gps_latitude BETWEEN -90 AND 90)
            AND (gps_longitude IS NULL OR gps_longitude BETWEEN -180 AND 180)
            AND (gps_accuracy IS NULL OR gps_accuracy >= 0)
        ) NOT VALID;
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_field_inspections_off_site_open
    ON field_inspections (entity_id, entity_location_id, inspection_date DESC)
    WHERE off_site AND off_site_reviewed_at IS NULL;

-- --------------------------------------------- field_inspection_evidence
CREATE TABLE IF NOT EXISTS field_inspection_evidence (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    inspection_id UUID NOT NULL REFERENCES field_inspections(id),
    kind VARCHAR(20) NOT NULL CHECK (kind IN ('photo', 'signature')),
    file_path TEXT NOT NULL UNIQUE,
    sha256 CHAR(64) NOT NULL,
    original_sha256 CHAR(64) NOT NULL,
    mime_type VARCHAR(30) NOT NULL CHECK (mime_type IN ('image/jpeg', 'image/png', 'image/webp')),
    size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
    width INTEGER,
    height INTEGER,
    exif_taken_at TIMESTAMPTZ,
    exif_latitude NUMERIC(9, 6),
    exif_longitude NUMERIC(9, 6),
    exif_distance_m NUMERIC(10, 1),
    device_captured_at TIMESTAMPTZ,
    uploaded_by UUID NOT NULL,
    server_received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    deleted_at TIMESTAMPTZ,
    deleted_by UUID
);

CREATE INDEX IF NOT EXISTS idx_field_evidence_inspection
    ON field_inspection_evidence (inspection_id, kind) WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_field_evidence_live_hash
    ON field_inspection_evidence (inspection_id, kind, sha256) WHERE deleted_at IS NULL;

-- Append-only: no DELETE; UPDATE only sets deleted_at/deleted_by once.
CREATE OR REPLACE FUNCTION field_evidence_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'FIELD_EVIDENCE_APPEND_ONLY' USING ERRCODE = 'check_violation';
    END IF;
    IF OLD.deleted_at IS NOT NULL
       OR NEW.deleted_at IS NULL
       OR (to_jsonb(NEW) - 'deleted_at' - 'deleted_by')
          IS DISTINCT FROM (to_jsonb(OLD) - 'deleted_at' - 'deleted_by') THEN
        RAISE EXCEPTION 'FIELD_EVIDENCE_APPEND_ONLY' USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_field_evidence_append_only ON field_inspection_evidence;
CREATE TRIGGER trg_field_evidence_append_only
    BEFORE UPDATE OR DELETE ON field_inspection_evidence
    FOR EACH ROW EXECUTE FUNCTION field_evidence_append_only();

-- Backfill: photos already registered in uploaded_files (no stored copy
-- re-hash possible: the registered hash stands for both digests).
INSERT INTO field_inspection_evidence (
    inspection_id, kind, file_path, sha256, original_sha256, mime_type,
    size_bytes, uploaded_by, server_received_at
)
SELECT uf.related_to_id, 'photo', uf.file_path, uf.file_hash, uf.file_hash,
       uf.mime_type, uf.file_size_bytes::int, uf.user_id, uf.uploaded_at
FROM uploaded_files uf
JOIN field_inspections fi ON fi.id = uf.related_to_id
WHERE uf.related_to_type = 'field_inspection'
  AND uf.file_hash ~ '^[0-9a-f]{64}$'
  AND uf.mime_type IN ('image/jpeg', 'image/png', 'image/webp')
  AND uf.file_size_bytes > 0
  AND NOT EXISTS (
      SELECT 1 FROM field_inspection_evidence e WHERE e.file_path = uf.file_path
  );

-- ---------------------------------------------------------- system_rules
INSERT INTO system_rules (rule_code, rule_category, name_es, name_fr, name_en,
                          description, rule_value, value_type)
SELECT v.code, 'compliance', v.es, v.fr, v.en, v.descr, v.val::jsonb, v.vtype
FROM (VALUES
    ('FIELD_GPS_MAX_ACCURACY_M',
     'Precisión GPS máxima (m)', 'Précision GPS maximale (m)', 'Maximum GPS accuracy (m)',
     'A company position is only captured from an inspection whose GPS accuracy '
     'is at most this many metres.', '50', 'number'),
    ('FIELD_OFFSITE_DISTANCE_M',
     'Distancia fuera de sitio (m)', 'Distance hors site (m)', 'Off-site distance (m)',
     'An inspection farther than this from the recorded company position is '
     'flagged for supervisor review (never blocked).', '150', 'number'),
    ('FIELD_PHOTO_REQUIRED_RESULTS',
     'Fotos obligatorias', 'Photos obligatoires', 'Mandatory photos',
     'Outcomes that require at least one photo: non_conforme (completion), '
     'mise_en_demeure, seal (proposal).',
     '["non_conforme", "mise_en_demeure", "seal"]', 'json')
) AS v(code, es, fr, en, descr, val, vtype)
WHERE NOT EXISTS (SELECT 1 FROM system_rules r WHERE r.rule_code = v.code);
