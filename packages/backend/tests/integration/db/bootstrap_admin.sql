-- Throwaway-database bootstrap for the DB test job (CI only).
-- init_database stops a fresh install with exit 4 until an active admin
-- exists: the permission migrations attribute their audit trail to it.
-- The password hash is not a bcrypt hash, so this account can never log in.
INSERT INTO users (id, email, password_hash, first_name, last_name, role, role_id, status)
SELECT '11111111-1111-1111-1111-111111111111'::uuid,
       'ci-admin@invalid.test', '!no-login', 'CI', 'Admin',
       'admin'::user_role_enum, r.id, 'active'::user_status_enum
FROM roles r
WHERE r.code = 'admin'
ON CONFLICT (id) DO NOTHING;
