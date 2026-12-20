"""Debts closed after M6:
1. inspection / MED / seal / mission PDFs fully translated (es / fr / en);
2. e-mail bodies per language (migration 360) + recipient-language rendering;
3. inspections export PDF never reuses a field signature (QR snapshot only);
4. non-transactional migrations (CREATE/DROP INDEX CONCURRENTLY) in the
   migration runner + concurrent rebuild of the 359 index (migration 361).
"""

import asyncio
import inspect
import pathlib
import re
import sys
from types import SimpleNamespace

import pytest

from app.modules.inspections.services import inspection_pdf_service as pdfs
from app.modules.inspections.services.field_scope import pdf_language

BACKEND = pathlib.Path(__file__).resolve().parents[2]
MIGRATIONS = BACKEND / "database" / "migrations"
TEMPLATES = BACKEND / "app" / "modules" / "inspections" / "templates"


def run(coro):
    return asyncio.run(coro)


# =========================================================== 1. PDF i18n

SPANISH_LABELS = [
    "Informe de", "Información general", "Informacion General", "Ubicación", "Ubicacion",
    "Zonas asignadas", "Resultados", "Agentes", "Inspecciones realizadas",
    "Inspecciones Realizadas", "Realizadas", "Objetivo", "Generado", "Notas",
    "Recaudados", "recaudados", "Promedio", "completado", "REPÚBLICA",
    "Plataforma", "Finalización", "Finalizacion", "Planificada", "Completada",
    "Asignado", "Ciudad:", "Zona:",
]


def _env():
    return pdfs.InspectionPDFService()._get_template


def _mission_html(language: str) -> str:
    texts = pdfs.TRANSLATIONS[language]
    tpl = _env()("mission_report.html")
    return tpl.render(
        language=language, texts=texts, logo_base64="", mission_id="abcdef12-0000",
        mission_date="2026-12-20", mission_title="M-1", supervisor_name="S",
        location_name="Malabo", status="completed", zone_names=["Z1 - Centro"],
        agents=[{"agent_name": "A", "status": "active", "target_inspections": 4,
                 "actual_inspections": 2, "assigned_zones": ["Z1"]}],
        inspections=[{"company_name": "C", "company_nif": "N", "zone_code": "Z1",
                      "agent_name": "A", "result": "non_conforme",
                      "payment_collected": False, "payment_amount": None}],
        actual_total=2, target_total=4, completion_pct=50, conforme=0,
        non_conforme=1, conformity_rate=0, collected_amount="0", avg_duration=12,
        started_at="", completed_at="", notes="n",
        m6=pdfs.mission_stats_view({}, language), qr_base64="", verification_code="",
        generated_at="2026-12-20 10:00 UTC",
    )


@pytest.mark.parametrize("language", ["fr", "en"])
def test_mission_report_has_no_spanish_label(language):
    html = _mission_html(language)
    leaks = [w for w in SPANISH_LABELS if w in html]
    assert not leaks, leaks
    assert pdfs.TRANSLATIONS[language]["mr_title"] in html
    assert pdfs.TRANSLATIONS[language]["mr_status_labels"]["completed"] in html
    assert f'lang="{language}"' in html


def test_mission_report_spanish_is_translated_spanish():
    html = _mission_html("es")
    assert "Informe de misión de campo" in html
    # The former Spanish template carried a French sentence.
    assert "Aucune inspection" not in html
    assert "Completada" in html and "No conforme" in html


def test_mission_report_empty_state_translated():
    tpl = _env()("mission_report.html")
    for lang in ("es", "fr", "en"):
        texts = pdfs.TRANSLATIONS[lang]
        html = tpl.render(language=lang, texts=texts, mission_id="abcdef12", agents=[],
                          inspections=[], zone_names=[], m6=None, status="planned")
        assert texts["mr_none"] in html


def test_translation_keys_identical_in_every_language():
    es = set(pdfs.TRANSLATIONS["es"])
    for lang in ("fr", "en"):
        assert set(pdfs.TRANSLATIONS[lang]) == es, lang
        assert (set(pdfs.TRANSLATIONS[lang]["mr_status_labels"])
                == set(pdfs.TRANSLATIONS["es"]["mr_status_labels"]))


def test_status_labels_cover_db_check_constraints():
    # field_missions / field_mission_agents / field_inspections.result
    codes = {"planned", "in_progress", "completed", "cancelled", "assigned",
             "active", "absent", "conforme", "non_conforme", "pending"}
    for lang in ("es", "fr", "en"):
        assert codes <= set(pdfs.TRANSLATIONS[lang]["mr_status_labels"]), lang


@pytest.mark.parametrize("name", ["inspection_report.html", "mise_en_demeure.html",
                                  "seal_report.html", "mission_report.html"])
def test_no_hardcoded_spanish_left_in_templates(name):
    src = (TEMPLATES / name).read_text(encoding="utf-8")
    for word in ("REPÚBLICA", "Plataforma", "Generado", "Ciudad:", "Zona:", "N° Reg:"):
        assert word not in src, (name, word)
    assert '<html lang="{{ language }}">' in src


@pytest.mark.parametrize("pref,expected", [
    ("fr", "fr"), ("en", "en"), ("es", "es"), ("pt", "es"), (None, "es"), ("FR", "fr"),
])
def test_pdf_language_follows_user_preference(pref, expected):
    assert pdf_language(SimpleNamespace(preferred_language=pref)) == expected


def test_pdf_routes_default_to_user_language():
    routes = (BACKEND / "app/modules/inspections/api/inspection_routes.py").read_text(encoding="utf-8")
    assert 'Query("es", pattern="^(es|fr|en)$")' not in routes
    assert routes.count("language or pdf_language(current_user)") == 3
    missions = (BACKEND / "app/modules/inspections/api/mission_routes.py").read_text(encoding="utf-8")
    assert "language=pdf_language(current_user)" in missions


# ===================================================== 2. e-mail languages

FIELD_TEMPLATES = ["mission_agent_assigned", "mission_started", "mission_completed_summary",
                   "mission_cancelled", "mission_daily_reminder", "field_plan_draft_ready",
                   "field_plan_approved"]
MIG_360 = MIGRATIONS / "360_email_body_languages.sql"


def _vars(html: str) -> set:
    return set(re.findall(r"\{\{([a-z_]+)\}\}", html))


def _bodies_360() -> dict:
    sql = MIG_360.read_text(encoding="utf-8")
    out = {}
    for m in re.finditer(r"'([a-z_]+)',\s*\$fr\$(.*?)\$fr\$,\s*\$en\$(.*?)\$en\$", sql, re.S):
        out[m.group(1)] = (m.group(2), m.group(3))
    return out


def test_migration_360_adds_columns_and_translates_all_field_templates():
    sql = MIG_360.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS html_content_fr TEXT" in sql
    assert "ADD COLUMN IF NOT EXISTS html_content_en TEXT" in sql
    # Never overwrites an administrator's later edit.
    assert "COALESCE(t.html_content_fr, v.fr)" in sql
    assert set(_bodies_360()) == set(FIELD_TEMPLATES)


def test_translated_bodies_keep_the_spanish_placeholders():
    seed = (MIGRATIONS / "357_field_planning.sql").read_text(encoding="utf-8")
    m6 = (MIGRATIONS / "359_mission_stats.sql").read_text(encoding="utf-8")
    bodies = _bodies_360()
    for code in FIELD_TEMPLATES:
        i = seed.index(f"'{code}',\n    '")
        es_block = seed[i:seed.index("\n)", i)]
        es_vars = _vars(es_block.split("'<div", 1)[1])
        if code == "mission_completed_summary":
            es_vars |= {"off_site_count", "mission_id", "site_url"} & _vars(m6)
        fr, en = bodies[code]
        assert _vars(fr) == es_vars, (code, "fr")
        assert _vars(en) == es_vars, (code, "en")
        assert "Estimado" not in fr + en and "misión" not in fr + en


def _handler():
    from app.modules.communications.handlers.notification_handler import (
        NotificationEventHandler,
    )
    return NotificationEventHandler


@pytest.mark.parametrize("lang,expected", [
    ("fr", "FR"), ("en", "EN"), ("es", "ES"), ("pt", "ES"), (None, "ES"),
])
def test_body_follows_recipient_language(lang, expected):
    tpl = {"html_content": "ES", "html_content_fr": "FR", "html_content_en": "EN"}
    assert _handler()._body_for_language(tpl, lang) == expected


def test_body_falls_back_to_spanish_when_untranslated():
    tpl = {"html_content": "ES", "html_content_fr": None, "html_content_en": ""}
    assert _handler()._body_for_language(tpl, "fr") == "ES"
    assert _handler()._body_for_language(tpl, "en") == "ES"
    assert _handler()._body_for_language(None, "fr") is None


def test_render_and_push_use_the_language_body():
    src = inspect.getsource(_handler())
    assert "html_content_fr, html_content_en" in src
    render = inspect.getsource(_handler()._render_template)
    push = inspect.getsource(_handler()._get_push_body)
    assert "_body_for_language(db_template, language)" in render
    assert "_body_for_language(db_template, language)" in push
    assert 'db_template["html_content"]' not in render + push


# ================================================ 3. export without signature

def test_export_route_no_longer_reads_a_field_signature():
    src = (BACKEND / "app/modules/inspections/api/filter_export_routes.py").read_text(encoding="utf-8")
    assert "agent_signature" not in src
    assert "supervisor_signature" not in src


def test_export_service_has_no_signature_parameter():
    from app.modules.inspections.services import export_service as es
    params = inspect.signature(es.InspectionExportService.export_inspections_pdf).parameters
    assert "supervisor_signature" not in params
    params = inspect.signature(es._build_inspections_pdf_html).parameters
    assert "supervisor_signature_base64" not in params


def test_export_html_authenticated_by_qr_not_signature():
    from app.modules.inspections.services import export_service as es
    html = es._build_inspections_pdf_html(
        entity_code="TESORO", date_range="2026-12-01 — 2026-12-20", total=1, conforme=1,
        non_conforme=0, total_collected=0.0, rows=[], qr_base64="QRDATA",
        supervisor_name="Sup <b>X</b>", verification_code="ABC-123",
    )
    assert "FIRMA DEL SUPERVISOR" not in html
    assert "data:image/png;base64,QRDATA" in html and "ABC-123" in html
    assert "Emitido por: Sup &lt;b&gt;X&lt;/b&gt;" in html  # escaped issuer
    assert html.count("data:image/png;base64,") <= 2  # logo + QR only


def test_export_snapshot_is_minimal():
    """The public verification page only shows the stored snapshot: figures,
    never names, signatures or personal data."""
    from app.modules.inspections.services import export_service as es
    src = inspect.getsource(es.InspectionExportService.export_inspections_pdf)
    i = src.index("register_snapshot(")
    snapshot = src[i:src.index("qr_base64", i)]
    for key in ("signature", "supervisor_name", "email", "phone", "nif"):
        assert key not in snapshot


# ============================================= 4. non-transactional runner

def _runner():
    # Same import as tests/test_init_database.py (scripts/ is not a package
    # installed on the path).
    if str(BACKEND) not in sys.path:
        sys.path.insert(0, str(BACKEND))
    from scripts.deploy import init_database
    return init_database


@pytest.mark.parametrize("sql,expected", [
    ("-- migrate:no-transaction\nCREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a);", True),
    ("\n\n  -- MIGRATE:NO-TRANSACTION  \nDROP INDEX CONCURRENTLY IF EXISTS i;", True),
    ("-- 361 header\n-- migrate:no-transaction\nCREATE INDEX ...;", False),
    ("BEGIN; CREATE INDEX i ON t (a); COMMIT;", False),
    ("", False),
])
def test_marker_must_be_the_first_line(sql, expected):
    assert _runner().is_no_transaction_migration(sql) is expected


@pytest.mark.parametrize("bad", [
    "CREATE INDEX IF NOT EXISTS i ON t (a)",                     # not concurrent
    "CREATE INDEX CONCURRENTLY i ON t (a)",                      # not idempotent
    "DROP INDEX CONCURRENTLY i",                                 # not idempotent
    "DROP TABLE t",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a); DELETE FROM t",
    "UPDATE t SET a = 1",
    "DO $$ BEGIN PERFORM 1; END $$",
    "CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a) /* x */",
    "BEGIN; CREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a); COMMIT",
    "-- only a comment",
])
def test_non_index_statements_are_refused(bad):
    r = _runner()
    with pytest.raises(r.NonTransactionalMigrationError):
        r.parse_no_transaction_statements("-- migrate:no-transaction\n" + bad + ";")


def test_migration_361_is_valid_and_rebuilds_the_359_index():
    r = _runner()
    sql = (MIGRATIONS / "361_field_inspections_site_index_concurrently.sql").read_text(encoding="utf-8")
    assert r.is_no_transaction_migration(sql)
    parsed = r.parse_no_transaction_statements(sql)
    assert [(k, n) for k, n, _ in parsed] == [
        ("create", "idx_field_inspections_entity_site_date_v2"),
        ("drop", "idx_field_inspections_entity_site_date"),
    ]
    # Same definition as 359 (columns + partial predicate).
    assert "(entity_id, entity_location_id, inspection_date DESC)" in parsed[0][2]
    assert "WHERE status <> 'cancelled'" in parsed[0][2]
    # 359 itself is untouched (checksummed once applied).
    m359 = (MIGRATIONS / "359_mission_stats.sql").read_text(encoding="utf-8")
    assert "CREATE INDEX IF NOT EXISTS idx_field_inspections_entity_site_date\n" in m359


class FakeConn:
    def __init__(self, invalid=(), in_tx=False):
        self.invalid = set(invalid)
        self.in_tx = in_tx
        self.executed = []

    def is_in_transaction(self):
        return self.in_tx

    async def fetchval(self, sql, *args):
        if "indisvalid" in sql:
            return True if args[0] in self.invalid else None
        return None

    async def execute(self, sql, *args):
        self.executed.append(" ".join(sql.split()))


SQL_361 = (MIGRATIONS / "361_field_inspections_site_index_concurrently.sql")


def test_statements_run_one_by_one_in_autocommit():
    r, conn = _runner(), FakeConn()
    run(r.apply_no_transaction_file(conn, SQL_361.read_text(encoding="utf-8"), "361.sql"))
    assert len(conn.executed) == 2
    assert conn.executed[0].startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS")
    assert conn.executed[1] == "DROP INDEX CONCURRENTLY IF EXISTS idx_field_inspections_entity_site_date"
    assert not any(e.startswith(("BEGIN", "COMMIT")) for e in conn.executed)


def test_invalid_index_from_an_interrupted_build_is_rebuilt():
    r = _runner()
    conn = FakeConn(invalid={"idx_field_inspections_entity_site_date_v2"})
    run(r.apply_no_transaction_file(conn, SQL_361.read_text(encoding="utf-8"), "361.sql"))
    assert conn.executed[0] == "DROP INDEX CONCURRENTLY IF EXISTS idx_field_inspections_entity_site_date_v2"
    assert conn.executed[1].startswith("CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_field_inspections_entity_site_date_v2")


def test_refused_inside_a_transaction_block():
    r, conn = _runner(), FakeConn(in_tx=True)
    with pytest.raises(r.NonTransactionalMigrationError):
        run(r.apply_no_transaction_file(conn, SQL_361.read_text(encoding="utf-8"), "361.sql"))
    assert conn.executed == []


def test_invalid_file_runs_nothing_and_is_not_recorded(tmp_path):
    r, conn = _runner(), FakeConn()
    f = tmp_path / "999_bad.sql"
    f.write_text("-- migrate:no-transaction\nCREATE INDEX CONCURRENTLY IF NOT EXISTS i ON t (a);\n"
                 "DROP TABLE t;\n", encoding="utf-8")
    result = r.ApplyResult()
    run(r.apply_one_file(conn, r.MigrationFile.from_path(f), mode="hybrid",
                         applied_by="test", result=result))
    assert result.failed == 1 and result.applied == 0
    assert conn.executed == []  # validated before running anything


@pytest.mark.parametrize("mode", ["hybrid", "strict", "legacy-compat"])
def test_valid_file_recorded_in_schema_migrations_in_every_mode(mode):
    r, conn = _runner(), FakeConn()
    result = r.ApplyResult()
    run(r.apply_one_file(conn, r.MigrationFile.from_path(SQL_361), mode=mode,
                         applied_by="test", result=result))
    assert result.applied == 1 and result.failed == 0
    assert conn.executed[-1].startswith("INSERT INTO schema_migrations")
    assert sum(e.startswith("CREATE INDEX CONCURRENTLY") for e in conn.executed) == 1


def test_strict_mode_raises_on_invalid_file(tmp_path):
    r, conn = _runner(), FakeConn()
    f = tmp_path / "998_bad.sql"
    f.write_text("-- migrate:no-transaction\nVACUUM t;\n", encoding="utf-8")
    with pytest.raises(r.NonTransactionalMigrationError):
        run(r.apply_one_file(conn, r.MigrationFile.from_path(f), mode="strict",
                             applied_by="test", result=r.ApplyResult()))
