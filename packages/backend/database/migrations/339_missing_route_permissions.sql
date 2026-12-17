-- ============================================================================
-- MIGRATION 339: Permissions required by routes but absent from `permissions`
-- Date: 2026-12-17
--
-- Security hardening 4c. Routes check these names, but no row existed, so
-- only the `admin` role (auto-granted everything) could reach them and every
-- other role intended by the design got 403:
--   company.unarchive    POST   /companies/{id}/unarchive         (migration 314
--   company.hard_delete  DELETE /companies/{id}                     intended them;
--                                                                   rows missing)
--   company.manage       POST   /companies/admin/create-with-license
--   admin.view_security  GET    /permissions/anomalies/overprivileged
--
-- Grants follow migration 314 for the company permissions; the two others go
-- to the admin back-office roles only. No grant widens access for an existing
-- user except supervisor_onrc (company.unarchive), as migration 314 decided.
-- Other misnamed checks (funcionario.verificacion.*, payments.update, users.*)
-- are fixed in code to the existing names instead.
-- trg_audit_role_permissions writes audit_logs.user_id from
-- app.current_user_id, defaulting to the nil UUID, which violates the FK to
-- users: that is why migration 314's grants never landed (the error was
-- swallowed by legacy replay). The audit actor is set explicitly below and the
-- migration fails loudly if no admin account exists.
-- Idempotent. Safe to re-run.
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
        RAISE EXCEPTION 'Migration 339: no active admin account to attribute the audit trail to';
    END IF;
    PERFORM set_config('app.current_user_id', v_actor::text, true);
END $$;

INSERT INTO permissions (name, resource, action, description, is_critical, module_name)
VALUES
  ('company.unarchive', 'company', 'unarchive',
   'Restaurar empresa archivada (admin)', true, 'company'),
  ('company.hard_delete', 'company', 'hard_delete',
   'Eliminar definitivamente una empresa (admin) — exige que la empresa este archivada previamente.',
   true, 'company'),
  ('company.manage', 'company', 'manage',
   'Crear empresa manualmente con licencia y obligaciones (back-office)', true, 'company'),
  ('admin.view_security', 'admin', 'view_security',
   'Ver anomalias de permisos (usuarios con privilegios excesivos)', true, 'admin')
ON CONFLICT (name) DO NOTHING;

INSERT INTO role_permissions (role_id, permission_id)
SELECT r.id, p.id
FROM roles r
CROSS JOIN permissions p
WHERE (r.code IN ('admin', 'super_admin')
       AND p.name IN ('company.unarchive', 'company.hard_delete', 'company.manage', 'admin.view_security'))
   OR (r.code = 'supervisor_onrc' AND p.name = 'company.unarchive')
   OR (r.code = 'admin_services' AND p.name = 'company.manage')
   OR (r.code = 'admin_security' AND p.name = 'admin.view_security')
ON CONFLICT DO NOTHING;

COMMIT;
