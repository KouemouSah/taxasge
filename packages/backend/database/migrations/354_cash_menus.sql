-- Migration 354: "Cash" menu group for the cash module (phase E6).
-- Roles use an explicit roles.menu_config (module-based menus). Each item is
-- gated by its permission in the sidebar; idempotent (skipped when a menu
-- with id 'cash' already exists).
BEGIN;

WITH grp AS (
    SELECT r.code,
           jsonb_build_object(
               'id', 'cash', 'icon', 'Wallet', 'titleKey', 'treasury.nav.cash',
               'items', (
                   CASE WHEN r.code IN ('agent_tesoro', 'agent_ayuntamiento', 'agent_camara', 'agent_oms_polyvalent')
                        THEN jsonb_build_array(jsonb_build_object(
                            'id', 'my_cash', 'href', '/dashboard/agent/treasury/cash', 'icon', 'Banknote',
                            'titleKey', 'treasury.nav.myCash', 'permission', 'cash_session.manage'))
                        ELSE '[]'::jsonb END
                 ||
                   CASE WHEN r.code IN ('supervisor_tesoro', 'supervisor_ayuntamiento', 'supervisor_camara')
                        THEN jsonb_build_array(
                            jsonb_build_object(
                                'id', 'cash_remittances', 'href', '/dashboard/agent/treasury/cash/remittances',
                                'icon', 'ListChecks', 'titleKey', 'treasury.nav.cashRemittances',
                                'permission', 'cash_remittance.validate'),
                            jsonb_build_object(
                                'id', 'cash_reports', 'href', '/dashboard/agent/treasury/cash/reports',
                                'icon', 'FileBarChart', 'titleKey', 'treasury.nav.cashReports',
                                'permission', 'cash_report.view'))
                        ELSE '[]'::jsonb END
               )
           ) AS menu
    FROM roles r
    WHERE r.code IN ('agent_tesoro', 'agent_ayuntamiento', 'agent_camara', 'agent_oms_polyvalent',
                     'supervisor_tesoro', 'supervisor_ayuntamiento', 'supervisor_camara')
      AND r.menu_config ? 'menus'
      AND NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements(r.menu_config->'menus') m WHERE m->>'id' = 'cash'
      )
)
UPDATE roles r
SET menu_config = jsonb_set(r.menu_config, '{menus}', (r.menu_config->'menus') || jsonb_build_array(grp.menu)),
    updated_at = NOW()
FROM grp
WHERE r.code = grp.code;

COMMIT;
