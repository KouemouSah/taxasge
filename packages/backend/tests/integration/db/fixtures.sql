-- Business dataset for the database tests (throwaway database only).
--
-- A fresh install holds the reference catalogue (bundles, zones, ministries,
-- roles) but no companies, licences or agents: the tests in this folder used
-- to sample those from the live database and skipped when none matched.
-- This file creates exactly what their sampling queries look for, built from
-- the seeded catalogue (no hard-coded catalogue ids):
--   * company A (ABACERIAS, zone A1): open licences 2025 and 2026, no
--     service request, obligations for every bundle line: tesoro over
--     several ministries (MIN_COMERCIO, MIN_HACIENDA...), municipal, chamber;
--   * company B (VIDEOS_CLUBS, zone A1): open 2026 licence holding only
--     tesoro obligations;
--   * a company owner (citizen) for each company;
--   * agents: agent_min_comercio, agent_min_hacienda (ministry agents with
--     an entity location) and agent_oms_polyvalent (TESORO counter).
-- Accounts are non-login ('!no-login' is not a bcrypt hash).
-- Idempotent (fixed ids + ON CONFLICT): safe to load twice.

BEGIN;

INSERT INTO users (id, email, password_hash, first_name, last_name, role, role_id, status)
SELECT v.id::uuid, v.email, '!no-login', v.first_name, 'Fixture', v.enum_role::user_role_enum,
       r.id, 'active'::user_status_enum
FROM (VALUES
    ('22222222-0000-0000-0000-000000000001', 'owner-a@fixture.invalid', 'OwnerA', 'citizen', 'citizen'),
    ('22222222-0000-0000-0000-000000000002', 'owner-b@fixture.invalid', 'OwnerB', 'citizen', 'citizen'),
    ('22222222-0000-0000-0000-000000000011', 'agent-comercio@fixture.invalid', 'Comercio', 'agent', 'agent_min_comercio'),
    ('22222222-0000-0000-0000-000000000012', 'agent-hacienda@fixture.invalid', 'Hacienda', 'agent', 'agent_min_hacienda'),
    ('22222222-0000-0000-0000-000000000013', 'agent-poly@fixture.invalid', 'Polyvalent', 'agent', 'agent_oms_polyvalent')
) AS v(id, email, first_name, enum_role, role_code)
JOIN roles r ON r.code = v.role_code
ON CONFLICT (id) DO NOTHING;

-- Agent profiles: the entity decides the ministry (trg_validate_agent_assignment).
INSERT INTO agent_profiles (user_id, agent_type, entity_id, entity_location_id, is_active)
SELECT v.user_id::uuid, v.agent_type, e.id,
       (SELECT el.id FROM entity_locations el WHERE el.entity_id = e.id ORDER BY el.id LIMIT 1),
       true
FROM (VALUES
    ('22222222-0000-0000-0000-000000000011', 'ministry_agent', 'MIN_COMERCIO'),
    ('22222222-0000-0000-0000-000000000012', 'ministry_agent', 'MIN_HACIENDA'),
    ('22222222-0000-0000-0000-000000000013', 'entity_agent', 'TESORO')
) AS v(user_id, agent_type, entity_code)
JOIN entities e ON e.code = v.entity_code
ON CONFLICT (user_id) DO NOTHING;

INSERT INTO companies (id, tax_id, legal_name, representante_legal)
VALUES ('33333333-0000-0000-0000-00000000000a', 'FIXTURE-A-0001', 'Abacería Fixture SL', 'Owner A'),
       ('33333333-0000-0000-0000-00000000000b', 'FIXTURE-B-0001', 'Videoclub Fixture SL', 'Owner B')
ON CONFLICT (id) DO NOTHING;

INSERT INTO user_company_roles (user_id, company_id, role, is_active)
VALUES ('22222222-0000-0000-0000-000000000001', '33333333-0000-0000-0000-00000000000a', 'company_owner', true),
       ('22222222-0000-0000-0000-000000000002', '33333333-0000-0000-0000-00000000000b', 'company_owner', true)
ON CONFLICT DO NOTHING;

INSERT INTO commercial_licenses (id, company_id, bundle_id, zone_id, fiscal_year, total_amount, status)
SELECT v.id::uuid, v.company_id::uuid, sb.id, z.id, v.fiscal_year, 0, 'open'
FROM (VALUES
    ('44444444-0000-0000-0000-0000000a2025', '33333333-0000-0000-0000-00000000000a', 'ABACERIAS', 2025),
    ('44444444-0000-0000-0000-0000000a2026', '33333333-0000-0000-0000-00000000000a', 'ABACERIAS', 2026),
    ('44444444-0000-0000-0000-0000000b2026', '33333333-0000-0000-0000-00000000000b', 'VIDEOS_CLUBS', 2026)
) AS v(id, company_id, bundle_code, fiscal_year)
JOIN service_bundles sb ON sb.bundle_code = v.bundle_code
JOIN commerce_zones z ON z.zone_code = 'A1'
ON CONFLICT (id) DO NOTHING;

-- One obligation per active bundle line of the licence's zone; company B
-- keeps only its tesoro lines.
INSERT INTO license_obligations (license_id, bundle_item_id, fiscal_service_id, fee_type,
                                 ministry_id, amount, status)
SELECT cl.id, i.id, i.fiscal_service_id, i.fee_type, i.ministry_id, i.amount, 'pending'
FROM commercial_licenses cl
JOIN service_bundle_items i ON i.bundle_id = cl.bundle_id AND i.zone_id = cl.zone_id AND i.is_active
WHERE cl.id IN ('44444444-0000-0000-0000-0000000a2025', '44444444-0000-0000-0000-0000000a2026',
                '44444444-0000-0000-0000-0000000b2026')
  AND (cl.company_id <> '33333333-0000-0000-0000-00000000000b' OR i.fee_type = 'tesoro')
ON CONFLICT (license_id, bundle_item_id) DO NOTHING;

UPDATE commercial_licenses cl
SET total_amount = t.total, obligations_total = t.n
FROM (SELECT license_id, sum(amount) AS total, count(*) AS n
      FROM license_obligations GROUP BY license_id) t
WHERE t.license_id = cl.id
  AND cl.id IN ('44444444-0000-0000-0000-0000000a2025', '44444444-0000-0000-0000-0000000a2026',
                '44444444-0000-0000-0000-0000000b2026');

COMMIT;
