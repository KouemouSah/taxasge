"""
Phase M7 — field control planning.

Rules pinned here (decisions 2026-12-19):
- a licence's risk score is explained (reasons) and only counts the debt of
  the planning entity; paid/complete licences are capped; a recent control
  lowers the score unless an expired formal notice needs the follow-up;
- coverage: never inspected / older than FIELD_COVERAGE_DAYS weighs most;
- the weekly proposal keeps neighbours together (city → zone → address),
  balances the load across agents, respects working days, absences, other
  missions and FIELD_MISSION_MAX_AGENTS; missed targets come back first;
- a plan is NEVER approved automatically: only the supervisor route
  approves; the weekly job only generates drafts;
- approval is serialised (advisory lock + draft row lock): two approvals
  → one wins (PLAN_NOT_DRAFT);
- the agents' conformity rate is no longer an auto-assignment criterion;
- biweekly templates follow their anchor week, not ISO week parity;
- template bodies are strict (unknown fields refused).

No database: pure functions, models, routes and source checks. The live
behaviour was verified in a rolled-back transaction on taxasge-dev.
"""

import ast
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.modules.inspections.services import field_planning_logic as L

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
MIGRATION = (ROOT / "database" / "migrations" / "357_field_planning.sql").read_text(encoding="utf-8")
TODAY = date(2027, 3, 10)  # a Wednesday


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


def _fn(rel: str, name: str) -> str:
    tree = ast.parse(_src(rel))
    node = next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == name
    )
    return ast.unparse(node)


def codes(reasons):
    return [r["code"] for r in reasons]


# ------------------------------------------------------------------ score
class TestRiskScore:
    def test_never_inspected_without_debt(self):
        score, reasons = L.score_licence({"license_status": "open"}, 365, TODAY)
        assert score == 25 and codes(reasons) == ["NEVER_INSPECTED"]

    def test_overdue_debt_scales_with_amount_capped(self):
        s1, r1 = L.score_licence({"overdue_count": 1, "overdue_amount": 50_000,
                                  "last_inspection_date": TODAY - timedelta(days=100)}, 365, TODAY)
        s2, _ = L.score_licence({"overdue_count": 1, "overdue_amount": 5_000_000,
                                 "last_inspection_date": TODAY - timedelta(days=100)}, 365, TODAY)
        assert s1 == 30 and "OVERDUE_DEBT" in codes(r1)
        assert s2 == 40  # 30 + amount bonus capped at 10

    def test_defaulted_plan_outranks_overdue_instalment(self):
        last = TODAY - timedelta(days=100)
        s_def, r_def = L.score_licence({"plan_defaulted": True, "instalment_overdue": True,
                                        "last_inspection_date": last}, 365, TODAY)
        s_ovd, r_ovd = L.score_licence({"instalment_overdue": True, "last_inspection_date": last},
                                       365, TODAY)
        assert s_def == 25 and codes(r_def) == ["PLAN_DEFAULTED"]
        assert s_ovd == 15 and codes(r_ovd) == ["INSTALMENT_OVERDUE"]

    def test_coverage_due_and_soon(self):
        due, r_due = L.score_licence({"last_inspection_date": TODAY - timedelta(days=400)}, 365, TODAY)
        soon, r_soon = L.score_licence({"last_inspection_date": TODAY - timedelta(days=300)}, 365, TODAY)
        fresh, _ = L.score_licence({"last_inspection_date": TODAY - timedelta(days=100)}, 365, TODAY)
        assert (due, codes(r_due)) == (25, ["COVERAGE_DUE"])
        assert (soon, codes(r_soon)) == (10, ["COVERAGE_SOON"])
        assert fresh == 0

    def test_coverage_window_is_configurable(self):
        score, reasons = L.score_licence({"last_inspection_date": TODAY - timedelta(days=100)}, 90, TODAY)
        assert codes(reasons) == ["COVERAGE_DUE"] and score == 25

    def test_recent_control_lowers_score(self):
        score, reasons = L.score_licence({"overdue_count": 1, "overdue_amount": 0,
                                          "last_inspection_date": TODAY - timedelta(days=5)}, 365, TODAY)
        assert score == 9.0 and "RECENTLY_INSPECTED" in codes(reasons)

    def test_expired_med_keeps_full_score_even_if_recent(self):
        score, reasons = L.score_licence({"med_expired": True, "overdue_count": 1,
                                          "last_inspection_date": TODAY - timedelta(days=5)}, 365, TODAY)
        assert score == 55 and "RECENTLY_INSPECTED" not in codes(reasons)

    def test_paid_licence_capped(self):
        score, reasons = L.score_licence({"license_status": "paid", "seal_recent": True,
                                          "med_open": True}, 365, TODAY)
        assert score == L.PAID_CAP and codes(reasons)[-1] == "LICENCE_PAID"

    def test_score_never_exceeds_100(self):
        score, _ = L.score_licence({
            "overdue_count": 3, "overdue_amount": 9e9, "pending_count": 2, "plan_defaulted": True,
            "med_expired": True, "seal_recent": True,
        }, 365, TODAY)
        assert score == 100

    def test_risk_levels(self):
        assert L.risk_level(50) == "high" and L.risk_level(25) == "medium" and L.risk_level(24.9) == "low"


# ------------------------------------------------------------------ planning
def _agent(i, working=None, absent=(), busy=()):
    return {"agent_id": f"a{i}", "agent_profile_id": f"p{i}", "working_days": working,
            "absent_days": set(absent), "busy_days": set(busy)}


def _target(i, score=50.0, city="Malabo", zone="Z1", carried=None):
    return {"license_id": f"l{i}", "company_id": f"c{i}", "risk_score": score, "city_name": city,
            "zone_code": zone, "address": f"calle {i:03d}", "company_name": f"co {i}",
            "carried_from_target_id": carried}


class TestSlotsAndAllocation:
    WEEK = date(2027, 3, 15)  # Monday

    def test_week_helpers(self):
        assert L.week_start(TODAY) == date(2027, 3, 8)
        assert L.next_week_start(TODAY) == self.WEEK
        assert L.plan_days(L.week_start(TODAY), TODAY)[0] == TODAY  # past days skipped

    def test_slots_respect_working_days_absences_busy_and_max(self):
        days = [self.WEEK + timedelta(days=i) for i in range(7)]
        agents = [
            _agent(1),                                           # Mon-Fri
            _agent(2, absent={self.WEEK}),                       # absent Monday
            _agent(3, busy={self.WEEK + timedelta(days=1)}),     # other mission Tuesday
            _agent(4, working=[6]),                              # Saturday only
        ]
        slots = L.build_slots(agents, days, 10, max_agents_per_day=20)
        per_day = {}
        for s in slots:
            per_day.setdefault(s.day, []).append(s.agent_id)
        assert per_day[self.WEEK] == ["a1", "a3"]
        assert per_day[self.WEEK + timedelta(days=1)] == ["a1", "a2"]
        assert per_day[self.WEEK + timedelta(days=5)] == ["a4"]
        assert self.WEEK + timedelta(days=6) not in per_day  # Sunday: nobody works
        capped = L.build_slots([_agent(i) for i in range(5)], [self.WEEK], 10, max_agents_per_day=2)
        assert len(capped) == 2

    def test_selection_carried_first_then_risk(self):
        cands = [_target(1, 80), _target(2, 10, carried="t-old"), _target(3, 60), _target(4, 0)]
        chosen = L.select_targets(cands, capacity=3)
        assert [c["license_id"] for c in chosen] == ["l2", "l1", "l3"]
        assert all(c["license_id"] != "l4" for c in L.select_targets(cands, 10))  # zero risk skipped

    def test_allocation_balances_and_groups_neighbours(self):
        slots = L.build_slots([_agent(1), _agent(2)], [self.WEEK], 10, 20)
        targets = ([_target(i, city="Bata") for i in range(3)]
                   + [_target(i + 10, city="Malabo") for i in range(3)])
        placed = L.allocate(targets, slots)
        by_agent = {}
        for p in placed:
            by_agent.setdefault(p["agent_id"], []).append(p["city_name"])
        assert sorted(len(v) for v in by_agent.values()) == [3, 3]   # balanced
        assert all(len(set(v)) == 1 for v in by_agent.values())     # one city per agent
        orders = [p["planned_order"] for p in placed if p["agent_id"] == "a1"]
        assert orders == [1, 2, 3]

    def test_allocation_overflow_stays_unassigned(self):
        slots = L.build_slots([_agent(1)], [self.WEEK], 2, 20)
        placed = L.allocate([_target(i) for i in range(5)], slots)
        assert sum(1 for p in placed if p["agent_id"]) == 2
        assert sum(1 for p in placed if p["agent_id"] is None) == 3

    def test_no_slot_means_everything_unassigned(self):
        placed = L.allocate([_target(1)], [])
        assert placed[0]["agent_id"] is None and placed[0]["planned_date"] is None


class TestZones:
    def test_zones_ranked_by_total_risk(self):
        zones = {"z1": {"zone_code": "A", "name_es": "Centro", "zone_tier": "1"},
                 "z2": {"zone_code": "B", "name_es": "Norte", "zone_tier": "2"}}
        scored = [
            {"zone_id": "z1", "risk_score": 20, "risk_level": "low", "risk_reasons": [],
             "days_since_last_inspection": 10},
            {"zone_id": "z2", "risk_score": 60, "risk_level": "high",
             "risk_reasons": [{"code": "OVERDUE_DEBT"}], "days_since_last_inspection": None},
        ]
        out = L.zones_from_scored(scored, zones)
        assert [z["zone_code"] for z in out] == ["B", "A"]
        assert out[0]["suggested_priority"] == "high" and out[0]["pending_obligations_count"] == 1
        assert out[0]["days_since_last_inspection"] is None  # a licence never controlled

    def test_zone_suggestion_model_accepts_new_fields(self):
        from app.modules.inspections.models.mission import ZoneSuggestion
        z = ZoneSuggestion(zone_id="00000000-0000-0000-0000-000000000001", zone_code="A",
                           zone_name="x", zone_tier="1", suggested_priority="high",
                           risk_total=10.5, high_risk_count=1, licences_count=2)
        assert z.risk_total == 10.5

    def test_old_suggest_zones_sql_removed(self):
        assert "def suggest_zones" not in _src("modules/inspections/repositories/mission_repository.py")
        assert "scored_licences" in _fn("modules/inspections/services/mission_service.py", "suggest_zones")


# ------------------------------------------------------------------ templates
class TestTemplates:
    def test_biweekly_follows_anchor_across_year_end(self):
        tpl = {"recurrence": "biweekly", "day_of_week": 0, "anchor_date": date(2026, 12, 21)}
        assert L.template_due_on(tpl, date(2026, 12, 21))
        assert not L.template_due_on(tpl, date(2026, 12, 28))
        assert L.template_due_on(tpl, date(2027, 1, 4))   # ISO W53 → W1: parity would skip
        assert not L.template_due_on(tpl, date(2027, 1, 5))  # wrong weekday

    def test_biweekly_defaults_to_creation_week(self):
        tpl = {"recurrence": "biweekly", "day_of_week": 2, "created_at": datetime(2027, 3, 8, 9)}
        assert L.template_due_on(tpl, date(2027, 3, 10))
        assert not L.template_due_on(tpl, date(2027, 3, 17))

    def test_other_recurrences(self):
        assert L.template_due_on({"recurrence": "daily"}, TODAY)
        assert L.template_due_on({"recurrence": "weekly", "day_of_week": 2}, TODAY)
        assert L.template_due_on({"recurrence": "monthly", "day_of_month": 10}, TODAY)
        assert not L.template_due_on({"recurrence": "yearly"}, TODAY)

    def test_scheduler_uses_anchor_rule(self):
        body = ast.unparse(next(
                n for n in ast.walk(ast.parse((APP / "core" / "scheduler.py").read_text(encoding="utf-8")))
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_mission_auto_create"))
        assert "template_due_on" in body and "% 2" not in body

    def test_template_models_are_strict(self):
        from app.modules.inspections.models.planning import (
            MissionTemplateCreate, MissionTemplateUpdate,
        )
        with pytest.raises(ValidationError):
            MissionTemplateCreate(name="Ronda", recurrence="weekly")  # day_of_week missing
        with pytest.raises(ValidationError):
            MissionTemplateCreate(name="Ronda", recurrence="weekly", day_of_week=0, entity_id="x")
        with pytest.raises(ValidationError):
            MissionTemplateUpdate(recurrence="hourly")
        with pytest.raises(ValidationError):
            MissionTemplateUpdate(target_inspections_per_agent=500)
        ok = MissionTemplateCreate(name="Ronda", recurrence="monthly", day_of_month=5)
        assert ok.target_inspections_per_agent == 10

    def test_template_routes_take_models_and_check_site_agents(self):
        create = _fn("modules/inspections/api/mission_routes.py", "create_template")
        update = _fn("modules/inspections/api/mission_routes.py", "update_template")
        assert "data: MissionTemplateCreate" in create and "data: dict" not in create
        assert "data: MissionTemplateUpdate" in update and "data: dict" not in update
        refs = _fn("modules/inspections/api/mission_routes.py", "_validate_template_refs")
        assert "entity_location_id = $3" in refs and "AGENT_NOT_IN_SITE" in refs


# ------------------------------------------------------------------ assignment
class TestAutoAssigner:
    def test_conformity_rate_is_not_a_criterion(self):
        src = _src("modules/inspections/services/mission_auto_assigner.py")
        code = src.split('"""', 2)[2]  # without the module docstring
        assert "conforme" not in code and "conformity_rate" not in code

    def test_working_days_and_absences_filter(self):
        body = _fn("modules/inspections/services/mission_auto_assigner.py", "propose_assignments")
        assert "agent_absences" in body and "working_days" in body and "ISODOW" in body

    def test_availability_reports_absences(self):
        body = _fn("modules/inspections/repositories/mission_repository.py", "get_agents_availability")
        assert "agent_absences" in body and "is_working_day" in body
        assert "absence_reason" in body


# ------------------------------------------------------------------ approval & scope
class TestApprovalRules:
    SVC = "modules/inspections/services/field_planning_service.py"

    def test_job_never_approves(self):
        job = _fn(self.SVC, "run_weekly_generation")
        assert ".approve(" not in job and "generate_draft" in job
        sched = ast.unparse(next(
            n for n in ast.walk(ast.parse((APP / "core" / "scheduler.py").read_text(encoding="utf-8")))
            if isinstance(n, ast.AsyncFunctionDef) and n.name == "_field_plan_weekly"))
        assert ".approve(" not in sched and "pg_try_advisory_lock" in sched

    def test_approval_is_serialised_and_status_guarded(self):
        body = _fn(self.SVC, "approve")
        assert "_lock_site_week" in body and "lock=True" in body
        assert "PLAN_NOT_DRAFT" in body and "field_mission_agent:" in body
        assert body.index("_lock_site_week") < body.index("lock=True")

    def test_approval_revalidates_agents_and_dates(self):
        body = _fn(self.SVC, "approve")
        for code in ("PLAN_EMPTY", "PLAN_ITEMS_UNASSIGNED", "PLAN_DATE_PAST", "AGENT_UNAVAILABLE"):
            assert code in body
        assert "replanned" in body  # carried targets closed

    def test_scope_of_the_site(self):
        site = _fn(self.SVC, "site")
        assert "location_filter" in site and "ensure_in_scope" in site
        scope = _fn(self.SVC, "_city_scope")
        assert "CITY_SCOPED_ENTITIES" in scope and "is_main_office" in scope
        facts = _fn(self.SVC, "licence_facts")
        assert "lo.fee_type = ANY($5::text[])" in facts  # beneficiary entity debt only

    def test_only_supervisors(self):
        from app.modules.inspections.services.field_scope import FieldScopeError
        assert "SUPERVISOR_REQUIRED" in _fn(self.SVC, "supervisor_ctx")
        assert issubclass(FieldScopeError, ValueError)

    def test_error_messages_translated(self):
        from app.modules.inspections.services.field_scope import FIELD_ERROR_MESSAGES
        from app.modules.inspections.services import field_planning_service
        assert field_planning_service.FIELD_ERROR_MESSAGES is FIELD_ERROR_MESSAGES  # registered
        for code in ("PLAN_NOT_DRAFT", "PLAN_ALREADY_APPROVED", "AGENT_UNAVAILABLE",
                     "LICENCE_OUT_OF_PLAN_SCOPE", "PLAN_ITEMS_UNASSIGNED"):
            assert len(FIELD_ERROR_MESSAGES[code]) == 3

    def test_routes_permissions(self):
        from app.modules.inspections.api.planning_routes import router
        src = _src("modules/inspections/api/planning_routes.py")
        paths = {r.path for r in router.routes}
        for p in ("/inspections/planning/drafts", "/inspections/planning/drafts/{draft_id}/approve",
                  "/inspections/planning/coverage", "/inspections/planning/absences",
                  "/inspections/planning/missions/{mission_id}/targets"):
            assert p in paths
        assert src.count("Depends(_MANAGE)") >= 10
        assert 'permission_required("inspection.view_own")' in src
        itinerary = _fn("modules/inspections/api/planning_routes.py", "mission_targets")
        assert "MISSION_NOT_ASSIGNED" in itinerary and "ensure_in_scope" in itinerary

    def test_notifications_after_commit(self):
        route = _fn("modules/inspections/api/planning_routes.py", "approve_draft")
        assert route.index("FieldPlanningService.approve") < route.index("notify_plan_approved")

    def test_request_models_strict(self):
        from app.modules.inspections.models.planning import AbsenceCreate, PlanItemUpdate
        with pytest.raises(ValidationError):
            PlanItemUpdate()
        with pytest.raises(ValidationError):
            PlanItemUpdate(clear_assignment=True, agent_id="00000000-0000-0000-0000-000000000001")
        with pytest.raises(ValidationError):
            AbsenceCreate(agent_id="00000000-0000-0000-0000-000000000001",
                          date_from=date(2027, 1, 2), date_to=date(2027, 1, 1))
        with pytest.raises(ValidationError):
            AbsenceCreate(agent_id="00000000-0000-0000-0000-000000000001",
                          date_from=date(2027, 1, 1), date_to=date(2027, 1, 1), reason="holiday")


# ------------------------------------------------------------------ migration
class TestMigration:
    def test_tables_and_live_unicity(self):
        for t in ("agent_absences", "field_plan_drafts", "field_plan_draft_items", "mission_targets"):
            assert f"CREATE TABLE IF NOT EXISTS {t}" in MIGRATION
        assert "uq_field_plan_site_week_live" in MIGRATION and "WHERE status IN ('draft', 'approved')" in MIGRATION
        assert "UNIQUE (mission_id, license_id)" in MIGRATION

    def test_triggers_visit_and_miss(self):
        assert "trg_field_inspection_mission_target" in MIGRATION
        assert "SET status = 'visited'" in MIGRATION
        assert "trg_field_mission_targets_missed" in MIGRATION
        assert "SET status = 'missed'" in MIGRATION

    def test_rules_and_idempotency(self):
        assert "FIELD_COVERAGE_DAYS" in MIGRATION and "FIELD_PLAN_GENERATION_WEEKDAY" in MIGRATION
        assert MIGRATION.count("WHERE NOT EXISTS") >= 3
        assert "anchor_date" in MIGRATION and "plan_draft_id" in MIGRATION
