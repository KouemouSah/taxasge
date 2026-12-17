-- 340: atomic official receipt numbering (REC-YYYY-NNNNNN)
--
-- Before: numbers came from MAX(receipt_number)+1 under pg_advisory_xact_lock,
-- but callers ran outside a transaction, so the lock was released before the
-- number was persisted (two concurrent validations could compute the same
-- number); fallbacks used COUNT(*)+1 or a random suffix.
-- After: one row per year, incremented with a single atomic UPSERT. Gaps are
-- possible if a receipt fails after allocation; duplicates are not.

CREATE TABLE IF NOT EXISTS receipt_number_counters (
    year        integer PRIMARY KEY CHECK (year BETWEEN 2000 AND 2999),
    last_value  integer NOT NULL CHECK (last_value >= 0),
    updated_at  timestamptz NOT NULL DEFAULT now()
);

COMMENT ON TABLE receipt_number_counters IS
    'Per-year counter for official receipt numbers REC-YYYY-NNNNNN (see receipt_service.generate_receipt_number_from_db).';

-- Seed from receipts already issued so numbering continues without collision.
INSERT INTO receipt_number_counters (year, last_value)
SELECT CAST(SUBSTRING(receipt_number FROM '^REC-(\d{4})-') AS integer) AS year,
       MAX(CAST(SUBSTRING(receipt_number FROM '^REC-\d{4}-(\d+)$') AS integer)) AS last_value
FROM service_payments
WHERE receipt_number ~ '^REC-\d{4}-\d+$'
GROUP BY 1
ON CONFLICT (year) DO UPDATE
    SET last_value = GREATEST(receipt_number_counters.last_value, EXCLUDED.last_value),
        updated_at = now();
