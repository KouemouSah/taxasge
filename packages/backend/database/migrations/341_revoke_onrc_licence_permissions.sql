-- ============================================================================
-- MIGRATION 341: ONRC has no access to commercial licences
-- Date: 2026-12-17
--
-- Business decision (2026-12-17): the commercial registry (ONRC) does not
-- process licence dossiers. agent_onrc / supervisor_onrc held
-- fiscal_service.view_bundles, process_obligations and manage_bundles, and
-- because ONRC is not an OMS processor role the licence scope resolved to the
-- global view: ONRC could read and process every licence of every entity.
-- The code now also fails closed (license_routes.get_agent_scope); this
-- migration removes the grants themselves.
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
        RAISE EXCEPTION 'Migration 341: no active admin account to attribute the audit trail to';
    END IF;
    PERFORM set_config('app.current_user_id', v_actor::text, true);
END $$;

DELETE FROM role_permissions rp
USING roles r, permissions p
WHERE rp.role_id = r.id
  AND rp.permission_id = p.id
  AND r.code IN ('agent_onrc', 'supervisor_onrc')
  AND p.name IN (
      'fiscal_service.view_bundles',
      'fiscal_service.process_obligations',
      'fiscal_service.manage_bundles'
  );

COMMIT;
