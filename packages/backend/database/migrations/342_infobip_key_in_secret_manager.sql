-- ============================================================================
-- MIGRATION 342: Infobip API key moves to Secret Manager
-- Date: 2026-12-17
--
-- Decision 2026-12-17: the Infobip key is read from Secret Manager
-- (`infobip-api-key`), never from communication_provider_settings. The DB
-- copy was encrypted with a key derived from the leaked pre-rotation JWT
-- secret (incident 2026-12-14) and has already been cleared.
-- sender_id: the code always sent "Facil" while the row said "TaxasGE"; the
-- row is now the single source (get_sms_service), so it is aligned on the
-- sender actually registered and used.
-- Idempotent.
-- ============================================================================

BEGIN;

UPDATE communication_provider_settings
SET api_key_encrypted = NULL,
    config = jsonb_set(COALESCE(config::jsonb, '{}'::jsonb), '{sender_id}', '"Facil"'::jsonb),
    updated_at = now()
WHERE provider_code = 'INFOBIP_SMS'
  AND (api_key_encrypted IS NOT NULL
       OR COALESCE(config::jsonb ->> 'sender_id', '') <> 'Facil');

COMMIT;
