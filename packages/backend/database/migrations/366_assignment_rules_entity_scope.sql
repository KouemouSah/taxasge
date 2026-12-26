-- 366 — P8-3b: assignment rules keyed by entity code, JSON objects accepted
--
-- 1. conditions / actions are JSON objects (the API model, the web form and
--    the rules engine all read keys: item_types, min_amount, selection_strategy
--    ...). The baseline checks called jsonb_array_length(), which raises
--    "cannot get array length of a non-array" on an object: no rule could ever
--    be inserted. conditions may be empty (a catch-all rule for the entity),
--    actions may not (a rule must decide something).
-- 2. entity_id holds the owning entity CODE (what the web form sends and what
--    service_requests.entity_code carries); entity_type is copied from
--    entities.entity_type. Rows written with an entity UUID are normalised.
--    NULL entity_id = global rule (admin only, enforced by the API).
-- 3. payment_methods / payment_types / has_penalties are dropped from stored
--    conditions: no dispatcher ever sent those fields, so a rule using them
--    could never match (treasury payments go through the claim queue). The
--    API now refuses keys the engine does not evaluate.

BEGIN;

ALTER TABLE assignment_rules DROP CONSTRAINT IF EXISTS valid_conditions;
ALTER TABLE assignment_rules DROP CONSTRAINT IF EXISTS valid_actions;

DO $$ BEGIN
    ALTER TABLE assignment_rules ADD CONSTRAINT valid_conditions
        CHECK (jsonb_typeof(conditions) = 'object');
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

DO $$ BEGIN
    ALTER TABLE assignment_rules ADD CONSTRAINT valid_actions
        CHECK (jsonb_typeof(actions) = 'object' AND actions <> '{}'::jsonb);
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

UPDATE assignment_rules
SET conditions = conditions - 'payment_methods' - 'payment_types' - 'has_penalties'
WHERE conditions ?| ARRAY['payment_methods', 'payment_types', 'has_penalties'];

UPDATE assignment_rules r
SET entity_id = e.code, entity_type = e.entity_type
FROM entities e
WHERE r.entity_id = e.id::text;

COMMENT ON COLUMN assignment_rules.entity_id IS
    'Owning entity code (entities.code); NULL = global rule applying to every entity';
COMMENT ON COLUMN assignment_rules.entity_type IS
    'entities.entity_type of the owning entity (derived by the API, never client input); global for a global rule';

COMMIT;
