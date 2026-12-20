"""Phase M6 — field control statistics, mission report and site scoping of
analytics / exports (BOLA: cross-site and cross-entity refusal)."""

import asyncio
import io
import csv
import pathlib
from datetime import date
from uuid import uuid4

import pytest

from app.modules.inspections.services import mission_stats_service as mss
from app.modules.inspections.services.mission_stats_service import (
    MissionStatsService,
    derive_kpis,
    ratio,
    target_summary,
    validate_period,
)
from app.modules.inspections.services.field_scope import FieldError, FieldScopeError

BACKEND = pathlib.Path(__file__).resolve().parents[2]
MIGRATION = BACKEND / "database" / "migrations" / "359_mission_stats.sql"

ENTITY, SITE_A, SITE_B = uuid4(), uuid4(), uuid4()


def run(coro):
    return asyncio.run(coro)


def site_ctx(**kw):
    """Site-bound supervisor (not main office) of SITE_A."""
    ctx = {"is_supervisor": True, "entity_id": ENTITY, "entity_location_id": SITE_A,
           "entity_code": "TESORO", "is_main_office": False}
    ctx.update(kw)
    return ctx


def main_office_ctx():
    return site_ctx(is_main_office=True)


# ------------------------------------------------------------------ pure

class TestPure:
    def test_ratio(self):
        assert ratio(1, 4) == 0.25
        assert ratio(3, 0) == 0.0
        assert ratio(None, None) == 0.0

    def test_target_summary_replanned_counts_missed(self):
        t = target_summary({"planned": 2, "visited": 5, "missed": 1, "replanned": 2, "bogus": 9})
        assert t["total"] == t["due"] == 10   # unknown status ignored
        assert t["missed"] == 3               # replanned = not visited for this mission
        assert t["pending"] == 2
        assert t["completion_rate"] == 0.5

    def test_target_summary_empty(self):
        assert target_summary({}) == {"total": 0, "due": 0, "visited": 0, "missed": 0,
                                      "pending": 0, "completion_rate": 0.0}

    def test_kpis(self):
        k = derive_kpis({"inspections": 10, "off_site": 2, "photo_required": 4, "photo_ok": 3,
                         "med_issued": 4, "med_settled": 1, "seals_applied": 1, "non_conforme": 5})
        assert k == {"off_site_rate": 0.2, "evidence_coverage": 0.75, "med_conversion_rate": 0.25,
                     "seal_rate": 0.1, "non_conformity_rate": 0.5}

    def test_evidence_coverage_full_when_nothing_required(self):
        assert derive_kpis({"inspections": 3})["evidence_coverage"] == 1.0

    @pytest.mark.parametrize("d_from,d_to", [
        (date(2026, 12, 10), date(2026, 12, 1)),     # reversed
        (date(2025, 1, 1), date(2026, 12, 1)),       # > 366 days
    ])
    def test_period_refused(self, d_from, d_to):
        with pytest.raises(FieldError) as e:
            validate_period(d_from, d_to)
        assert e.value.code == "STATS_PERIOD_INVALID"

    def test_period_ok(self):
        validate_period(date(2026, 1, 1), date(2026, 12, 31))

    def test_trigger_sql_covers_three_outcomes(self):
        sql = mss.inspection_agg_sql("$5::text[]")
        assert "fi.result = ANY($5::text[])" in sql
        assert "'mise_en_demeure' = ANY($5::text[])" in sql
        assert "'seal' = ANY($5::text[])" in sql
        assert "ev.deleted_at IS NULL" in sql  # withdrawn photos do not count

    def test_public_summary_whitelist(self):
        out = MissionStatsService.public_summary({
            "site_name": "Malabo", "summary": {"inspections": 4, "conforme": 3, "non_conforme": 1,
                                               "collected_amount": 90000},
            "agents": [{"agent_name": "X"}]})
        assert out == {"site": "Malabo", "inspections": 4, "conforme": 3, "non_conforme": 1}


# ------------------------------------------------------------ fake conn

class StatsConn:
    """Records every query; returns neutral aggregates."""

    def __init__(self, agents=None, mission=None):
        self.calls = []
        self.agents = agents or []
        self.mission = mission

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        if "COUNT(DISTINCT fi.agent_id)" in sql:
            return len(self.agents)
        return None

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if "FROM field_missions fm" in sql and "WHERE fm.id" in sql:
            return self.mission
        if "WITH m AS" in sql:
            return {"total": 2, "completed": 1, "cancelled": 0, "open": 1,
                    "targets": {"visited": 3, "missed": 1}}
        return {"inspections": sum(a["inspections"] for a in self.agents)}

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if "GROUP BY fi.agent_id" in sql:
            return self.agents
        return []

    def args_of(self, fragment):
        return [a for s, a in self.calls if fragment in s]


class TestPeriodScope:
    def test_non_supervisor_refused(self):
        with pytest.raises(FieldScopeError) as e:
            run(MissionStatsService.period_stats(
                StatsConn(), site_ctx(is_supervisor=False), date(2026, 12, 1), date(2026, 12, 20)))
        assert e.value.code == "SUPERVISOR_ONLY"

    def test_site_bound_cannot_ask_other_site(self):
        with pytest.raises(FieldScopeError) as e:
            run(MissionStatsService.period_stats(
                StatsConn(), site_ctx(), date(2026, 12, 1), date(2026, 12, 20),
                location_id=SITE_B, with_coverage=False))
        assert e.value.code == "OTHER_SITE"

    def test_site_bound_forced_to_own_site_no_site_breakdown(self):
        conn = StatsConn()
        out = run(MissionStatsService.period_stats(
            conn, site_ctx(), date(2026, 12, 1), date(2026, 12, 20), with_coverage=False))
        assert out["entity_location_id"] == str(SITE_A)
        assert out["sites"] == []
        # Every aggregate is bound to entity + own site.
        for sql, args in conn.calls:
            if "field_inspections fi" in sql and "WHERE" in sql:
                assert args[0] == ENTITY and args[3] == SITE_A, sql[:80]
        cash = conn.args_of("FROM cash_sessions cs")[0]
        assert cash[0] == "TESORO" and cash[3] == SITE_A

    def test_main_office_sees_all_sites_or_filters_one(self):
        conn = StatsConn()
        out = run(MissionStatsService.period_stats(
            conn, main_office_ctx(), date(2026, 12, 1), date(2026, 12, 20), with_coverage=False))
        assert out["entity_location_id"] is None
        assert conn.args_of("GROUP BY fi.entity_location_id")  # per-site breakdown
        conn2 = StatsConn()
        run(MissionStatsService.period_stats(
            conn2, main_office_ctx(), date(2026, 12, 1), date(2026, 12, 20),
            location_id=SITE_B, with_coverage=False))
        assert not conn2.args_of("GROUP BY fi.entity_location_id")
        assert conn2.args_of("COUNT(DISTINCT fi.agent_id)")[0][3] == SITE_B

    def test_agent_targets_fetched_in_one_query(self):
        agents = [{"agent_id": uuid4(), "agent_name": f"A{i}", "inspections": i + 1} for i in range(5)]
        conn = StatsConn(agents=agents)
        out = run(MissionStatsService.period_stats(
            conn, site_ctx(), date(2026, 12, 1), date(2026, 12, 20), with_coverage=False))
        assert len(conn.args_of("mt.agent_id = ANY")) == 1  # no N+1
        assert out["agents_total"] == 5
        assert sum(a["inspections"] for a in out["agents"]) == out["summary"]["inspections"]

    def test_page_size_capped(self):
        conn = StatsConn()
        out = run(MissionStatsService.period_stats(
            conn, site_ctx(), date(2026, 12, 1), date(2026, 12, 20),
            page_size=10_000, with_coverage=False))
        assert out["page_size"] == 100


class TestMissionScope:
    def _mission(self, entity=ENTITY, site=SITE_A):
        return {"id": uuid4(), "entity_id": entity, "entity_location_id": site,
                "mission_date": date(2026, 12, 18), "status": "completed",
                "title": "T", "location_name": "S"}

    def test_other_entity_refused(self):
        with pytest.raises(FieldScopeError) as e:
            run(MissionStatsService.mission_stats(
                StatsConn(mission=self._mission(entity=uuid4())), site_ctx(), uuid4()))
        assert e.value.code == "OTHER_ENTITY"

    def test_other_site_refused(self):
        with pytest.raises(FieldScopeError) as e:
            run(MissionStatsService.mission_stats(
                StatsConn(mission=self._mission(site=SITE_B)), site_ctx(), uuid4()))
        assert e.value.code == "OTHER_SITE"

    def test_missing_mission(self):
        with pytest.raises(FieldError) as e:
            run(MissionStatsService.mission_stats(StatsConn(mission=None), site_ctx(), uuid4()))
        assert e.value.code == "MISSION_NOT_FOUND"

    def test_main_office_reads_other_site(self):
        out = run(MissionStatsService.mission_stats(
            StatsConn(mission=self._mission(site=SITE_B)), main_office_ctx(), uuid4()))
        assert out["status"] == "completed" and out["site_name"] == "S"


# ------------------------------------------------- analytics service BOLA

class AgentConn:
    def __init__(self, agent_row):
        self.agent_row = agent_row
        self.calls = []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        if "FROM agent_profiles" in sql:
            return self.agent_row
        if "COUNT(DISTINCT fi.agent_id)" in sql:
            return {"count": 0}
        return None

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []

    async def fetchval(self, sql, *args):
        return 0


@pytest.fixture
def analytics(monkeypatch):
    from app.modules.inspections.services import analytics_service as asvc

    def use(ctx):
        async def _ctx(conn, user_id):
            return ctx
        monkeypatch.setattr(asvc.InspectionService, "resolve_inspector_context", _ctx)
        return asvc.AnalyticsService
    return use


class TestAnalyticsScope:
    def test_non_supervisor_is_403_coded(self, analytics):
        svc = analytics(site_ctx(is_supervisor=False))
        with pytest.raises(FieldScopeError) as e:
            run(svc.get_trends(AgentConn(None), uuid4()))
        assert e.value.code == "SUPERVISOR_ONLY" and e.value.status_code == 403

    def test_agent_of_other_site_refused(self, analytics):
        svc = analytics(site_ctx())
        conn = AgentConn({"entity_id": ENTITY, "entity_location_id": SITE_B})
        with pytest.raises(FieldScopeError) as e:
            run(svc.get_agent_detail(conn, uuid4(), uuid4()))
        assert e.value.code == "OTHER_SITE"

    def test_agent_of_other_entity_refused(self, analytics):
        svc = analytics(site_ctx())
        conn = AgentConn({"entity_id": uuid4(), "entity_location_id": SITE_A})
        with pytest.raises(FieldScopeError) as e:
            run(svc.get_agent_detail(conn, uuid4(), uuid4()))
        assert e.value.code == "OTHER_ENTITY"

    def test_compare_agents_other_site_refused(self, analytics):
        svc = analytics(site_ctx())
        conn = AgentConn({"entity_id": ENTITY, "entity_location_id": SITE_B})
        with pytest.raises(FieldScopeError):
            run(svc.get_comparison(conn, uuid4(), "agents", [str(uuid4()), str(uuid4())]))

    def test_compare_zone_ids_validated(self, analytics):
        svc = analytics(site_ctx())
        with pytest.raises(ValueError):
            run(svc.get_comparison(AgentConn(None), uuid4(), "zones", ["x", str(uuid4())]))

    def test_site_bound_other_site_param_refused(self, analytics):
        svc = analytics(site_ctx())
        with pytest.raises(FieldScopeError) as e:
            run(svc.get_agent_performance(AgentConn(None), uuid4(), location_id=SITE_B))
        assert e.value.code == "OTHER_SITE"

    @pytest.mark.parametrize("method,kwargs", [
        ("get_agent_performance", {}),
        ("get_trends", {}),
        ("get_zone_analytics", {}),
    ])
    def test_queries_bound_to_own_site(self, analytics, method, kwargs):
        svc = analytics(site_ctx())
        conn = AgentConn(None)
        run(getattr(svc, method)(conn, uuid4(), **kwargs))
        fi_calls = [a for s, a in conn.calls if "field_inspections" in s]
        assert fi_calls and all(SITE_A in a for a in fi_calls)

    def test_zone_analytics_site_bound_skips_matview(self, analytics):
        svc = analytics(site_ctx())
        conn = AgentConn(None)
        run(svc.get_zone_analytics(conn, uuid4()))
        assert not [s for s, _ in conn.calls if "mv_inspection_zone_analytics" in s]

    def test_priority_zones_scoped_to_entity_fees_and_site(self, analytics, monkeypatch):
        from app.modules.inspections.services.field_planning_service import FieldPlanningService

        async def fees(conn, code):
            return ["tesoro"]
        monkeypatch.setattr(FieldPlanningService, "entity_fee_types", fees)
        svc = analytics(site_ctx())
        conn = AgentConn(None)
        run(svc.get_priority_zones(conn, uuid4()))
        args = [a for s, a in conn.calls if "zone_obligations" in s][0]
        assert args[2] == SITE_A and args[3] == ["tesoro"]


# ------------------------------------------------------------- exports

class ExportConn:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self.rows


class TestExports:
    def test_csv_formula_neutralised_and_site_filter(self):
        from app.modules.inspections.services.export_service import InspectionExportService
        rows = [{
            "inspection_date": date(2026, 12, 18), "agent_name": "@agent",
            "company_name": '=HYPERLINK("http://evil")', "company_nif": "+123",
            "zone_code": "Z1", "result": "conforme", "status": "completed",
            "payment_amount": 0, "mise_en_demeure_issued": False, "seal_applied": False,
            "duration_minutes": 5, "notes": "-cmd",
        }]
        conn = ExportConn(rows)
        out = run(InspectionExportService.export_inspections_csv(
            conn, ENTITY, {"entity_location_id": SITE_A}))
        text = out.decode("utf-8-sig")
        data = list(csv.reader(io.StringIO(text), delimiter=";"))[1]
        assert data[1] == "'@agent" and data[2].startswith("'=") and data[3] == "'+123"
        assert data[11] == "'-cmd"
        sql, args = conn.calls[0]
        assert "fi.entity_location_id = $2" in sql and args[1] == SITE_A

    def test_agents_csv_site_filter(self):
        from app.modules.inspections.services.export_service import InspectionExportService
        conn = ExportConn([])
        run(InspectionExportService.export_agents_csv(
            conn, ENTITY, date(2026, 12, 1), date(2026, 12, 20), location_id=SITE_A))
        sql, args = conn.calls[0]
        assert "fi.entity_location_id = $4" in sql and args[3] == SITE_A

    def test_field_stats_csv_total_equals_summary(self):
        from app.modules.inspections.services.export_service import field_stats_csv
        agents = [
            {"agent_name": "=A", "inspections": 3, "conforme": 2, "non_conforme": 1,
             "targets": {"due": 4, "visited": 3, "missed": 1, "completion_rate": 0.75}},
            {"agent_name": "B", "inspections": 2, "conforme": 2, "non_conforme": 0,
             "targets": {"due": 0, "visited": 0, "missed": 0, "completion_rate": 0}},
        ]
        summary = {"inspections": 5, "conforme": 4, "non_conforme": 1, "collected_amount": 0}
        rows = list(csv.reader(io.StringIO(field_stats_csv(agents, summary).decode("utf-8-sig")),
                               delimiter=";"))
        assert rows[1][0] == "'=A" and rows[1][8] == "75.0"
        total = rows[-1]
        assert total[0] == "TOTAL"
        assert int(total[1]) == sum(a["inspections"] for a in agents)
        assert int(total[2]) == sum(a["conforme"] for a in agents)

    def _route_scope(self, monkeypatch, ctx, requested):
        from app.modules.inspections.api import filter_export_routes as fer
        from app.modules.inspections.services.inspection_service import InspectionService

        async def _ctx(conn, user_id):
            return ctx
        monkeypatch.setattr(InspectionService, "resolve_inspector_context", _ctx)

        class U:
            id = str(uuid4())
            preferred_language = "fr"
        return run(fer._export_scope(None, U(), requested))

    def test_export_non_supervisor_403(self, monkeypatch):
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as e:
            self._route_scope(monkeypatch, site_ctx(is_supervisor=False), None)
        assert e.value.status_code == 403

    def test_export_other_site_403(self, monkeypatch):
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as e:
            self._route_scope(monkeypatch, site_ctx(), SITE_B)
        assert e.value.status_code == 403

    def test_export_site_bound_forced_to_own_site(self, monkeypatch):
        _, site = self._route_scope(monkeypatch, site_ctx(), None)
        assert site == SITE_A

    def test_export_main_office_all_sites(self, monkeypatch):
        _, site = self._route_scope(monkeypatch, main_office_ctx(), None)
        assert site is None


# ------------------------------------------------------ report & wiring

class TestReportAndWiring:
    FIG = {
        "summary": {"inspections": 4, "off_site": 1, "photo_required": 2, "photo_ok": 1,
                    "med_issued": 1, "med_settled": 0, "seals_proposed": 1, "seals_applied": 0},
        "kpis": {"off_site_rate": 0.25, "evidence_coverage": 0.5},
        "targets": {"total": 5, "due": 5, "visited": 4, "missed": 1, "completion_rate": 0.8},
        "field_cash": {"sessions": 1, "payments": 2, "booked_cash": 50000, "unremitted": 0},
        "agents": [{"agent_name": "A", "inspections": 4, "off_site": 1,
                    "targets": {"visited": 4, "due": 5}}],
    }

    @pytest.mark.parametrize("lang", ["es", "fr", "en"])
    def test_report_section_in_three_languages(self, lang):
        from app.modules.inspections.services.inspection_pdf_service import mission_stats_view
        v = mission_stats_view(self.FIG, lang)
        assert v["has_targets"] and len(v["rows"]) == 9
        assert ("80%" in dict(v["rows"]).values())
        assert v["agents"][0] == {"name": "A", "inspections": 4, "visited": 4, "due": 5, "off_site": 1}

    def test_template_renders_section(self):
        from app.modules.inspections.services.inspection_pdf_service import (
            TRANSLATIONS, InspectionPDFService, mission_stats_view,
        )
        tpl = InspectionPDFService()._get_template("mission_report.html")
        values = {k: "" for k in (
            "actual_total", "avg_duration", "collected_amount", "completed_at", "completion_pct",
            "conforme", "conformity_rate", "generated_at", "location_name", "logo_base64",
            "mission_date", "mission_id", "mission_title", "non_conforme", "notes", "qr_base64",
            "started_at", "status", "supervisor_name", "target_total", "verification_code")}
        html = tpl.render(texts=TRANSLATIONS["fr"], m6=mission_stats_view(self.FIG, "fr"), agents=[],
                          inspections=[], zone_names=[], **values)
        assert "Plan, preuves et caisse" in html and "Hors site" in html

    def test_llm_tool_registered_read_only(self):
        from app.modules.shared.services import supervisor_planning_tools as spt
        assert "field_stats" in spt.PLANNING_FUNCTION_MAP
        assert "field_stats" in spt.PLANNING_PROMPT_FRAGMENT

    def test_routes_and_permissions(self):
        from app.modules.inspections.api.analytics_routes import router as ar
        from app.modules.inspections.api.mission_routes import router as mr
        paths = {r.path for r in ar.routes} | {r.path for r in mr.routes}
        assert "/inspections/analytics/mission-stats" in paths
        assert "/inspections/analytics/mission-stats/export" in paths
        assert any(p.endswith("/{mission_id}/stats") for p in paths)

    def test_migration_idempotent(self):
        sql = MIGRATION.read_text(encoding="utf-8")
        assert "CREATE INDEX IF NOT EXISTS idx_field_inspections_entity_site_date" in sql
        assert "NOT LIKE '%{{off_site_count}}%'" in sql

    def test_notification_carries_off_site_count(self):
        from app.modules.communications.handlers import notification_handler as nh
        assert "off_site_count" in nh._MISSION_KEYS
        src = (BACKEND / "app/modules/inspections/services/mission_service.py").read_text(encoding="utf-8")
        assert '"off_site_count"' in src

    def test_error_code_translated(self):
        from app.modules.inspections.services.field_scope import FIELD_ERROR_MESSAGES
        assert len(FIELD_ERROR_MESSAGES["STATS_PERIOD_INVALID"]) == 3


def test_mission_conformity_excludes_cancelled_inspections():
    """Cancelled inspections never weigh on the mission conformity rate."""
    import inspect as _inspect
    from app.modules.inspections.repositories import mission_repository as mr
    src = _inspect.getsource(mr)
    i = src.index("Conformity from inspections linked to missions")
    block = src[i:i + 700]
    assert "fi.status != 'cancelled'" in block
