-- =============================================================================
-- 359 — Phase M6: field control statistics & mission reports
-- =============================================================================
-- Idempotent (safe to run twice).
--
-- 1. Site-scoped statistics: every analytics / export / statistics query now
--    filters field_inspections on (entity_id, entity_location_id, period).
--    The existing (entity_id, inspection_date) index forces a filter on the
--    site for every row of the entity; this composite index serves the
--    site-bound supervisors (the large majority) directly.
-- 2. mission_completed_summary e-mail: number of off-site visits to review
--    and a link to the mission page (statistics + report PDF with QR).
--    Unprefixed path: the locale middleware redirects to the reader's locale.
-- =============================================================================

BEGIN;

CREATE INDEX IF NOT EXISTS idx_field_inspections_entity_site_date
    ON field_inspections (entity_id, entity_location_id, inspection_date DESC)
    WHERE status <> 'cancelled';

UPDATE email_templates
SET html_content = replace(
        html_content,
        '<li>Cobrado en efectivo: {{collected_amount}} XAF</li>
</ul>',
        '<li>Cobrado en efectivo: {{collected_amount}} XAF</li>
<li>Controles fuera de sitio por revisar: {{off_site_count}}</li>
</ul>
<p><a href="{{site_url}}/dashboard/supervisor/inspections/missions/{{mission_id}}">Ver la misión, sus estadísticas y el informe PDF</a></p>'
    ),
    variables = (
        SELECT jsonb_agg(DISTINCT v ORDER BY v)
        FROM jsonb_array_elements_text(
            COALESCE(variables::jsonb, '[]'::jsonb) || '["off_site_count", "mission_id", "site_url"]'::jsonb
        ) AS v
    ),
    updated_at = NOW()
WHERE template_code = 'mission_completed_summary'
  AND html_content NOT LIKE '%{{off_site_count}}%';

COMMIT;
