-- 367 — P8-4: assignment permissions are for agents, supervisors and admins
--
-- citizen held assignment.view; business and accountant held assignment.view
-- and assignment.list (migration 197 copied an accountant permission list).
-- GET /api/v1/assignments/ filtered only agents and supervisors, so such an
-- account received EVERY assignment of every entity. The route now refuses
-- callers without an agent profile; the grants are removed as well
-- (defence in depth: no assignment screen exists for these roles).
-- The permission registry sync at boot only adds role grants it declares,
-- and declares none for these roles, so the removal holds.

BEGIN;

-- audit_role_permissions_change logs the revocation under app.current_user_id
-- (FK to users): attribute it to the oldest admin account.
DO $$
DECLARE actor uuid;
BEGIN
    SELECT id INTO actor FROM users WHERE role = 'admin' ORDER BY created_at LIMIT 1;
    IF actor IS NOT NULL THEN
        PERFORM set_config('app.current_user_id', actor::text, true);
    END IF;
END $$;

DELETE FROM role_permissions rp
USING roles r, permissions p
WHERE rp.role_id = r.id
  AND rp.permission_id = p.id
  AND r.code IN ('citizen', 'business', 'accountant')
  AND p.name LIKE 'assignment.%';

DELETE FROM user_permissions up
USING users u, permissions p
WHERE up.user_id = u.id
  AND up.permission_id = p.id
  AND u.role::text IN ('citizen', 'business', 'accountant')
  AND p.name LIKE 'assignment.%'
  AND up.granted = true;

COMMIT;
