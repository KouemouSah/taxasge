-- ============================================================================
-- MIGRATION 343: AI analyst and request-review permissions, scoped by role
-- Date: 2026-12-17 (phase B, plan PAYMENTS_SCOPE_VERIFICATION_2026-12-17)
--
-- State before this migration (taxasge-dev, verified):
--   * analyst.ask, queue.review, service_request.review and
--     service_request.update were granted to NO role. Only users.role
--     'admin' reached the analyst; the review/escalation routes answered 403
--     to every agent.
--   * The profile of role supervisor_cnedoge_pasaporte had
--     is_supervisor = false, so the analyst treated a supervisor as a field
--     agent.
--
-- Grants (the data scope is enforced in code, not here):
--   * analyst.ask            → agent_tesoro + every supervisor_* role
--                              (AnalystScope: own entity + children, own site
--                              when on a satellite site; TESORO = payments it
--                              collects).
--   * service_request.review → every agent_* and supervisor_* role except the
--     service_request.update   treasury ones (validate/reject documents,
--                              appointment arrival/no-show, checklist,
--                              reschedule — each route checks the request's
--                              entity with AgentScope, phase 4b).
--   * queue.review           → every supervisor_* role except treasury
--                              (resolve escalations of their entity).
-- admin.* / identifiers.* stay admin-only (untouched).
-- Audit actor set explicitly (see migration 339). Idempotent.
-- ============================================================================

BEGIN;

DO $$
DECLARE
    v_actor uuid;
BEGIN
    SELECT u.id INTO v_actor
    FROM users u
    JOIN roles r ON r.id = u.role_id
    WHERE r.code IN ('super_admin', 'admin') AND u.status = 'active'
    ORDER BY (r.code = 'super_admin') DESC, u.created_at
    LIMIT 1;
    IF v_actor IS NULL THEN
        RAISE EXCEPTION 'Migration 343: no active admin account to attribute the audit trail to';
    END IF;
    PERFORM set_config('app.current_user_id', v_actor::text, true);
END $$;

WITH wanted(role_code, perm_name) AS (
    SELECT r.code, 'analyst.ask'
    FROM roles r
    WHERE r.code = 'agent_tesoro' OR r.code LIKE 'supervisor\_%'
    UNION ALL
    SELECT r.code, p.perm
    FROM roles r
    CROSS JOIN (VALUES ('service_request.review'), ('service_request.update')) AS p(perm)
    WHERE (r.code LIKE 'agent\_%' OR r.code LIKE 'supervisor\_%')
      AND r.code NOT IN ('agent_tesoro', 'supervisor_tesoro')
    UNION ALL
    SELECT r.code, 'queue.review'
    FROM roles r
    WHERE r.code LIKE 'supervisor\_%' AND r.code <> 'supervisor_tesoro'
)
INSERT INTO role_permissions (role_id, permission_id, granted)
SELECT r.id, p.id, true
FROM wanted w
JOIN roles r ON r.code = w.role_code
JOIN permissions p ON p.name = w.perm_name
WHERE NOT EXISTS (
    SELECT 1 FROM role_permissions rp
    WHERE rp.role_id = r.id AND rp.permission_id = p.id
);

-- A grant row that exists with granted = false is an explicit denial: keep it.

-- Supervisor flag must match the role the profile's user holds.
UPDATE agent_profiles ap
SET is_supervisor = true
FROM users u
JOIN roles r ON r.id = u.role_id
WHERE ap.user_id = u.id
  AND r.code LIKE 'supervisor\_%'
  AND ap.is_supervisor IS DISTINCT FROM true;

COMMIT;
