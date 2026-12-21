-- migrate:no-transaction
-- =============================================================================
-- 361 — Rebuild the M6 statistics index without blocking writes
-- =============================================================================
-- 359 created idx_field_inspections_entity_site_date inside a transaction,
-- i.e. with a plain CREATE INDEX that blocks INSERT/UPDATE on
-- field_inspections for the whole build. 359 cannot be edited (applied
-- migrations are checksummed), so the index is rebuilt here CONCURRENTLY under
-- a new name, then the old one is dropped CONCURRENTLY.
--
-- Executed statement by statement in autocommit by
-- scripts/deploy/init_database.py (marker on the first line). Only
-- CREATE/DROP INDEX CONCURRENTLY IF [NOT] EXISTS is allowed in such a file;
-- an INVALID index left by an interrupted build is dropped and rebuilt.
-- Idempotent: safe to run twice.
-- =============================================================================

CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_field_inspections_entity_site_date_v2
    ON field_inspections (entity_id, entity_location_id, inspection_date DESC)
    WHERE status <> 'cancelled';

DROP INDEX CONCURRENTLY IF EXISTS idx_field_inspections_entity_site_date;
