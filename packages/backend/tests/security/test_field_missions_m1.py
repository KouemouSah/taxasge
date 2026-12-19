"""
Phase M1 — field missions / inspections / seals: integrity and security.

Each block pins one decision or one hole closed on 2026-12-18:
- one scope rule (entity + site; municipal = own city) for every field route;
- an inspection only uses today's active mission of its agent, same site;
- field collection: cash only, canonical lock order, row-count check,
  DB-level idempotency (unique live payment per inspection + client key),
  instalment-plan obligations refused;
- seals: never auto-approved (escalation instead), proposal on the
  inspection's OWN expired unsettled notice, conditional decision, no
  self-approval, approval suspends the licence only, rejection notified;
- a formal notice is settled when its obligations are paid;
- several missions per site and day; one per template and date.

No database: pure functions, fake connections and source checks. The live
behaviour was verified in a rolled-back transaction on taxasge-dev.
"""

import ast
import re
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.modules.inspections.services import field_scope as fs
from app.modules.inspections.services.field_scope import (
    FieldConflictError,
    FieldError,
    FieldScopeError,
)

APP = Path(__file__).resolve().parents[2] / "app"
MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "database" / "migrations" / "349_field_missions_integrity.sql"
).read_text(encoding="utf-8")


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


def _fn(rel: str, name: str) -> str:
    tree = ast.parse(_src(rel))
    node = next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == name
    )
    return ast.unparse(node)


ENT, OTHER_ENT = uuid4(), uuid4()
SITE_A, SITE_B = uuid4(), uuid4()
CITY_A, CITY_B = uuid4(), uuid4()


def ctx(code="TESORO", main=False, sup=False, site=SITE_A, city=CITY_A, entity=ENT):
    return {
        "entity_id": entity, "entity_location_id": site, "entity_code": code,
        "is_main_office": main, "is_supervisor": sup, "city_id": city,
    }


# ─── a) one scope rule ──────────────────────────────────────────────

class TestScope:
    def test_national_main_office_supervisor_sees_every_site(self):
        c = ctx(main=True, sup=True)
        assert fs.location_filter(c) is None
        assert fs.location_filter(c, SITE_B) == SITE_B
        fs.ensure_in_scope(c, ENT, SITE_B)

    @pytest.mark.parametrize("c", [
        ctx(main=False, sup=True),                       # site supervisor
        ctx(main=True, sup=False),                       # main-office agent
        ctx(code="AYUNTAMIENTO", main=True, sup=True),   # municipal head office
        ctx(code="CAMARA_COMERCIO", main=True, sup=True),
    ])
    def test_site_bound_callers_stay_on_their_site(self, c):
        assert fs.location_filter(c) == SITE_A
        with pytest.raises(FieldScopeError) as e:
            fs.location_filter(c, SITE_B)        # asking for another site: refused
        assert e.value.code == "OTHER_SITE"
        with pytest.raises(FieldScopeError) as e:
            fs.ensure_in_scope(c, ENT, SITE_B)
        assert e.value.code == "OTHER_SITE"

    def test_other_entity_always_refused(self):
        with pytest.raises(FieldScopeError) as e:
            fs.ensure_in_scope(ctx(main=True, sup=True), OTHER_ENT, SITE_A)
        assert e.value.code == "OTHER_ENTITY"

    def test_municipal_jurisdiction_is_the_city(self):
        fs.ensure_jurisdiction(ctx(code="AYUNTAMIENTO"), CITY_A)
        with pytest.raises(FieldScopeError) as e:
            fs.ensure_jurisdiction(ctx(code="AYUNTAMIENTO"), CITY_B)
        assert e.value.code == "OUT_OF_JURISDICTION"

    def test_national_entities_inspect_anywhere(self):
        fs.ensure_jurisdiction(ctx(code="TESORO"), CITY_B)
        fs.ensure_jurisdiction(ctx(code="MIN_COMERCIO"), CITY_B)

    def test_no_duplicated_city_scope_list_in_field_code(self):
        for rel in ("modules/inspections/api/inspection_routes.py",
                    "modules/inspections/api/analytics_routes.py",
                    "modules/inspections/services/inspection_service.py",
                    "modules/inspections/services/mission_service.py"):
            assert "CITY_SCOPED = {" not in _src(rel), rel


class TestErrorShape:
    def test_coded_error_translated_with_status(self):
        e = fs.to_http(FieldConflictError("PAYMENT_ALREADY_COLLECTED"), "fr")
        assert e.status_code == 409
        assert e.detail["error_code"] == "PAYMENT_ALREADY_COLLECTED"
        assert e.detail["detail"] == e.detail["message_fr"]
        assert {"message_es", "message_fr", "message_en"} <= set(e.detail)
        assert fs.to_http(FieldScopeError("OTHER_SITE")).status_code == 403
        assert fs.to_http(FieldError("MISSION_NOT_ACTIVE")).status_code == 422

    def test_plain_value_error_stays_422_text(self):
        e = fs.to_http(ValueError("boom"))
        assert e.status_code == 422 and e.detail == "boom"

    def test_every_code_has_three_languages(self):
        for code, msgs in fs.FIELD_ERROR_MESSAGES.items():
            assert len(msgs) == 3 and all(m.strip() for m in msgs), code


# ─── b) create_inspection: mission + jurisdiction ───────────────────

class FakeConn:
    """Minimal asyncpg stand-in: answers by SQL fragment."""

    def __init__(self, answers):
        self.answers = answers
        self.queries = []

    def _answer(self, sql):
        self.queries.append(sql)
        for frag, value in self.answers.items():
            if frag in sql:
                return value(sql) if callable(value) else value
        return None

    async def fetchrow(self, sql, *a):
        return self._answer(sql)

    async def fetchval(self, sql, *a):
        return self._answer(sql)

    async def fetch(self, sql, *a):
        return self._answer(sql) or []

    async def execute(self, sql, *a):
        self.queries.append(sql)
        return "OK"

    def transaction(self):
        conn = self

        class _T:
            async def __aenter__(self_inner):
                return conn

            async def __aexit__(self_inner, *exc):
                return False
        return _T()


class TestMissionUse:
    async def _check(self, mission, c=None):
        from app.modules.inspections.services.inspection_service import InspectionService
        conn = FakeConn({"FROM field_missions fm": mission})
        await InspectionService._ensure_mission_usable(conn, c or ctx(), uuid4(), uuid4())

    def _m(self, **kw):
        base = {"entity_id": ENT, "entity_location_id": SITE_A, "status": "planned",
                "mission_date": date.today(), "is_member": True}
        base.update(kw)
        return base

    @pytest.mark.asyncio
    async def test_valid_mission(self):
        await self._check(self._m())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mission,code", [
        (None, "MISSION_NOT_FOUND"),
        ({"entity_id": OTHER_ENT}, "OTHER_ENTITY"),
        ({"entity_location_id": SITE_B}, "OTHER_SITE"),
        ({"is_member": False}, "MISSION_NOT_ASSIGNED"),
        ({"status": "completed"}, "MISSION_NOT_ACTIVE"),
        ({"mission_date": date.today() - timedelta(days=1)}, "MISSION_NOT_ACTIVE"),
    ])
    async def test_refused(self, mission, code):
        m = None if mission is None else self._m(**mission)
        with pytest.raises(FieldError) as e:
            await self._check(m)
        assert e.value.code == code

    def test_create_checks_jurisdiction_and_mission_before_insert(self):
        src = _fn("modules/inspections/services/inspection_service.py", "create_inspection")
        assert src.index("ensure_jurisdiction(ctx") < src.index("InspectionRepository.create(")
        assert src.index("_ensure_mission_usable(") < src.index("InspectionRepository.create(")

    def test_mission_link_is_stored(self):
        src = _fn("modules/inspections/repositories/inspection_repository.py", "create")
        assert "mission_id, zone_id" in src
        assert "data.get('mission_id')" in src and "data.get('zone_id')" in src

    def test_snapshot_counts_only_obligations_in_agent_scope(self):
        # M2: the scoped count lives in obligation_stats, shared by the
        # creation snapshot and the live recomputation at completion.
        src = _fn("modules/inspections/services/inspection_service.py", "create_inspection")
        assert "InspectionService.obligation_stats(conn, license_id, user_id)" in src
        stats = _fn("modules/inspections/services/inspection_service.py", "obligation_stats")
        assert "agent_obligation_scope(conn, user_id)" in stats
        assert "obligations_out_of_scope(" in stats

    def test_formal_notice_limited_to_own_entity_obligations(self):
        src = _fn("modules/inspections/services/inspection_service.py", "issue_mise_en_demeure")
        assert "FieldScopeError('OBLIGATIONS_OUT_OF_SCOPE')" in src


# ─── c) collect_field_payment ───────────────────────────────────────

COLLECT = "modules/inspections/services/collection_service.py"


class TestCollect:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("method", ["mobile_money", "card", "bank_transfer"])
    async def test_only_cash_in_the_field(self, method):
        from app.modules.inspections.services.collection_service import CollectionService
        with pytest.raises(FieldError) as e:
            # refused before any database access (conn=None)
            await CollectionService.collect_field_payment(
                None, uuid4(), uuid4(), [uuid4()], method, Decimal("1000"),
            )
        assert e.value.code == "FIELD_METHOD_NOT_ALLOWED"

    def test_request_model_lets_the_service_answer_with_a_code(self):
        from app.modules.inspections.models.inspection import FieldCollectRequest
        r = FieldCollectRequest(obligation_ids=[uuid4()], method="mobile_money", amount=10)
        assert r.method == "mobile_money"     # refused by the service, coded + translated
        assert FieldCollectRequest(obligation_ids=[uuid4()], amount=10).method == "cash"

    def test_canonical_lock_order(self):
        src = _fn(COLLECT, "collect_field_payment")
        lic = src.index("FROM commercial_licenses")
        insp = src.index("SELECT payment_collected FROM field_inspections")
        obl = src.index("FROM license_obligations lo")
        ins = src.index("INSERT INTO service_payments")
        upd = src.index("UPDATE license_obligations")
        assert lic < insp < obl < ins < upd
        assert "FOR UPDATE" in src[lic:insp] and "FOR UPDATE" in src[insp:obl]
        assert "SET LOCAL lock_timeout = '3s'" in src

    def test_already_collected_checked_under_the_lock(self):
        src = _fn(COLLECT, "collect_field_payment")
        lock = src.index("SELECT payment_collected FROM field_inspections")
        check = src.index("FieldConflictError('PAYMENT_ALREADY_COLLECTED')")
        assert lock < check

    def test_obligation_update_row_count_must_match(self):
        src = _fn(COLLECT, "collect_field_payment")
        assert "RETURNING id" in src
        assert "if len(moved) != len(set(obligation_ids)):" in src
        assert "raise FieldConflictError('OBLIGATIONS_CHANGED')" in src

    def test_instalment_plan_obligations_refused(self):
        src = _fn(COLLECT, "collect_field_payment")
        assert "o['status'] == 'selected'" in src
        assert "FieldError('INSTALMENT_PLAN_ACTIVE')" in src

    def test_db_idempotency(self):
        assert re.search(r"CREATE UNIQUE INDEX IF NOT EXISTS uq_sp_field_inspection_live\s+"
                         r"ON service_payments \(field_inspection_id\)", MIGRATION)
        assert "uq_sp_field_client_key" in MIGRATION
        src = _fn(COLLECT, "collect_field_payment")
        assert "client_request_key" in src
        assert "except asyncpg.UniqueViolationError" in src
        # the cache-based guard is gone from the collect route
        route = _fn("modules/inspections/api/inspection_routes.py", "collect_payment")
        assert "check_idempotency_or_replay" not in route
        assert "_validate_idempotency_key" in route and "client_key=client_key" in route

    @pytest.mark.asyncio
    async def test_replay_returns_the_existing_payment(self):
        from app.modules.inspections.services.collection_service import CollectionService
        pid, srid = uuid4(), uuid4()
        conn = FakeConn({"client_request_key = $2": {
            "id": pid, "payment_reference": "FLD-1", "service_request_id": srid,
            "total_amount": Decimal("5000"), "payment_method": "cash",
            "workflow_status": "field_collected", "obligation_count": 2,
        }})
        r = await CollectionService.collect_field_payment(
            conn, uuid4(), uuid4(), [uuid4()], "cash", Decimal("5000"),
            client_key="retry-key-0001",
        )
        assert r["replayed"] is True and r["payment_id"] == str(pid)
        assert not any("INSERT" in q for q in conn.queries)


# ─── d) seals ───────────────────────────────────────────────────────

SVC = "modules/inspections/services/inspection_service.py"


class TestSeals:
    def test_no_auto_approval_path_left(self):
        forbidden = ("auto_approve_expired_seals", "batch_auto_approve_seals",
                     "get_auto_approve_seals", "auto-approve-seals",
                     "inspection-auto-approve-seals", "_inspection_auto_approve_seals")
        for path in APP.rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            for word in forbidden:
                assert word not in text, f"{word} in {path}"

    def test_escalation_never_changes_status(self):
        src = _fn(SVC, "escalate_pending_seals")
        update = src[src.index("UPDATE field_inspections"):src.index("RETURNING")]
        assert "SET seal_escalated_at = NOW()" in update
        assert "status =" not in update.replace("fi.status = 'seal_proposed'", "")
        assert "seal_approved" not in src
        assert "FIELD_SEAL_ESCALATION_HOURS" in src

    def test_escalation_job_and_cron_wired(self):
        sched = _src("core/scheduler.py")
        assert '"inspection-seal-escalation"' in sched
        assert "InspectionService.escalate_pending_seals(db)" in sched
        routes = _src("modules/inspections/api/inspection_routes.py")
        assert '@router.post("/cron/escalate-seals")' in routes

    def test_seal_never_deactivates_the_company(self):
        src = _src(SVC)
        assert "UPDATE companies SET is_active" not in src
        approve = _fn(SVC, "approve_seal")
        assert "UPDATE commercial_licenses" in approve
        assert "seal_license_previous_status" in approve
        assert "'license_suspended'" in approve

    def test_decision_is_conditional_and_locked(self):
        approve = _fn(SVC, "approve_seal")
        lic = approve.index("FROM commercial_licenses WHERE id = $1 FOR UPDATE")
        insp = approve.index("FROM field_inspections WHERE id = $1 FOR UPDATE")
        assert lic < insp                      # canonical lock order
        assert approve.count("WHERE id = $1 AND status = 'seal_proposed'") == 2
        assert approve.count("FieldConflictError('SEAL_NOT_PENDING')") >= 2

    def test_proposal_does_not_apply_the_seal(self):
        propose = _fn(SVC, "propose_seal")
        update = propose[propose.index("UPDATE field_inspections"):propose.index("RETURNING id")]
        assert "seal_applied" not in update
        assert "WHERE id = $1 AND status IN ('in_progress', 'mise_en_demeure')" in update
        assert "FOR UPDATE" in propose

    def test_rejection_is_notified(self):
        from app.core.events.event_types import EventType
        from app.modules.communications.handlers.notification_handler import (
            EVENT_NOTIFICATION_MAP, _TEMPLATE_TO_PUSH_TYPE,
        )
        assert EventType.SEAL_REJECTED.value == "inspection.seal.rejected"
        assert EVENT_NOTIFICATION_MAP[EventType.SEAL_REJECTED].template_code == "seal_rejected"
        assert _TEMPLATE_TO_PUSH_TYPE["seal_rejected"] == "SEAL_REJECTED"
        assert "'seal_rejected'" in MIGRATION      # e-mail template seeded
        assert "EventType.SEAL_REJECTED" in _fn(SVC, "approve_seal")

    @pytest.mark.asyncio
    async def test_self_approval_refused(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as mod
        sup = uuid4()
        insp = {"id": uuid4(), "agent_id": sup, "entity_id": ENT, "entity_location_id": SITE_A,
                "status": "seal_proposed", "license_id": uuid4(), "company_id": uuid4()}

        async def resolve(conn, uid):
            return ctx(sup=True)

        async def get_by_id(conn, iid):
            return dict(insp)
        monkeypatch.setattr(mod.InspectionService, "resolve_inspector_context", resolve)
        monkeypatch.setattr(mod.InspectionRepository, "get_by_id", get_by_id)
        conn = FakeConn({"SELECT license_id FROM field_inspections": {"license_id": insp["license_id"]},
                         "FROM commercial_licenses": {"id": insp["license_id"], "status": "active"},
                         "FROM field_inspections WHERE id = $1 FOR UPDATE": {"id": insp["id"]}})
        with pytest.raises(FieldScopeError) as e:
            await mod.InspectionService.approve_seal(conn, insp["id"], sup, True)
        assert e.value.code == "SEAL_SELF_APPROVAL"
        assert not any(q.lstrip().startswith("UPDATE") for q in conn.queries)

    @pytest.mark.asyncio
    async def test_supervisor_of_another_site_refused(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as mod
        insp = {"id": uuid4(), "agent_id": uuid4(), "entity_id": ENT, "entity_location_id": SITE_B,
                "status": "seal_proposed", "license_id": uuid4()}

        async def resolve(conn, uid):
            return ctx(sup=True)                 # site supervisor of SITE_A

        async def get_by_id(conn, iid):
            return dict(insp)
        monkeypatch.setattr(mod.InspectionService, "resolve_inspector_context", resolve)
        monkeypatch.setattr(mod.InspectionRepository, "get_by_id", get_by_id)
        conn = FakeConn({"SELECT license_id FROM field_inspections": {"license_id": insp["license_id"]}})
        with pytest.raises(FieldScopeError) as e:
            await mod.InspectionService.approve_seal(conn, insp["id"], uuid4(), True)
        assert e.value.code == "OTHER_SITE"


class TestFormalNoticeRules:
    def _med(self, **kw):
        base = {"mise_en_demeure_issued": True, "status": "mise_en_demeure",
                "mise_en_demeure_deadline": datetime.now(timezone.utc) - timedelta(hours=1),
                "mise_en_demeure_obligations": [str(uuid4())], "license_id": uuid4(),
                "med_settled_at": None}
        base.update(kw)
        return base

    async def _check(self, med, unpaid=1):
        from app.modules.inspections.services.inspection_service import InspectionService
        await InspectionService._ensure_unpaid_expired_med(
            FakeConn({"FROM license_obligations": unpaid}), med,
        )

    @pytest.mark.asyncio
    async def test_expired_unpaid_own_notice_allows_the_proposal(self):
        await self._check(self._med())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("med,unpaid,code", [
        ({"med_settled_at": datetime.now(timezone.utc)}, 1, "MED_SETTLED"),
        ({}, 0, "MED_SETTLED"),                               # paid, not yet settled
        ({"mise_en_demeure_issued": False}, 1, "SEAL_MED_REQUIRED"),
        ({"mise_en_demeure_deadline": datetime.now(timezone.utc) + timedelta(hours=5)}, 1,
         "SEAL_MED_REQUIRED"),
        ({"status": "completed"}, 1, "SEAL_MED_REQUIRED"),
    ])
    async def test_refused(self, med, unpaid, code):
        with pytest.raises(FieldError) as e:
            await self._check(self._med(**med), unpaid)
        assert e.value.code == code

    def test_proposal_uses_the_inspection_own_notice(self):
        propose = _fn(SVC, "propose_seal")
        assert "_ensure_unpaid_expired_med(conn, inspection)" in propose
        assert "WHERE company_id = $1" not in propose     # no more "any notice of the company"


# ─── e) settlement ──────────────────────────────────────────────────

class TestSettlement:
    def test_payment_completion_settles_notices(self):
        src = _fn("modules/fiscal_services/services/license_service.py", "on_payment_completed")
        assert "InspectionService.settle_formal_notices(" in src
        assert "async with conn.transaction():" in src       # savepoint, never undoes the payment

    def test_settlement_rule(self):
        src = _fn(SVC, "settle_formal_notices")
        assert "fi.med_settled_at IS NULL" in src and "SET med_settled_at = NOW()" in src
        assert "'seal_rejected'" in src and "'completed'" in src
        assert "FOR UPDATE OF fi" in src

    def test_sla_ignores_settled_notices(self):
        src = _fn("modules/inspections/services/field_sla_service.py", "_check_expired_med")
        assert "fi.med_settled_at IS NULL" in src

    def test_dashboard_overdue_ignores_settled_notices(self):
        src = _fn("modules/inspections/repositories/inspection_repository.py",
                  "get_supervisor_dashboard_cte")
        assert "med_settled_at IS NULL" in src


# ─── f/g) missions ──────────────────────────────────────────────────

class TestMissions:
    def test_several_missions_per_site_and_day(self):
        assert "DROP CONSTRAINT IF EXISTS field_missions_entity_id_entity_location_id_mission_date_key" in MIGRATION
        assert re.search(r"uq_field_missions_template_date\s+ON field_missions \(template_id, mission_date\)",
                         MIGRATION)
        for path in APP.rglob("*.py"):
            assert "ON CONFLICT (entity_id, entity_location_id, mission_date)" not in \
                path.read_text(encoding="utf-8"), path

    def test_template_runs_are_idempotent(self):
        for src in (_src("core/scheduler.py"),
                    _fn("modules/inspections/api/mission_routes.py", "run_template")):
            assert "ON CONFLICT (template_id, mission_date)" in src
        run = _fn("modules/inspections/api/mission_routes.py", "run_template")
        assert "data: dict" not in run and "TemplateRunRequest" in run
        assert "{e}" not in run                          # no internal error text in the 500

    def test_completed_only_through_the_endpoint(self):
        from app.modules.inspections.services.mission_service import VALID_TRANSITIONS
        assert "completed" not in VALID_TRANSITIONS["in_progress"]

    @pytest.mark.asyncio
    async def test_put_completed_refused(self, monkeypatch):
        from app.modules.inspections.services import mission_service as ms

        async def resolve(conn, uid):
            return ctx(sup=True)

        async def scoped(conn, c, mid, lock=False):
            return {"id": mid, "status": "in_progress", "entity_id": ENT,
                    "entity_location_id": SITE_A}
        monkeypatch.setattr(ms.InspectionService, "resolve_inspector_context", resolve)
        monkeypatch.setattr(ms, "_scoped_mission", scoped)
        with pytest.raises(FieldError) as e:
            await ms.MissionService.update_mission(None, uuid4(), uuid4(), {"status": "completed"})
        assert e.value.code == "MISSION_COMPLETE_VIA_ENDPOINT"

    @pytest.mark.asyncio
    async def test_scoped_mission_refuses_other_site(self, monkeypatch):
        from app.modules.inspections.services import mission_service as ms

        async def get_by_id(conn, mid):
            return {"id": mid, "entity_id": ENT, "entity_location_id": SITE_B}
        monkeypatch.setattr(ms.MissionRepository, "get_by_id", get_by_id)
        with pytest.raises(FieldScopeError) as e:
            await ms._scoped_mission(None, ctx(sup=True), uuid4())
        assert e.value.code == "OTHER_SITE"

    @pytest.mark.asyncio
    async def test_assign_checks_profile_and_locks(self, monkeypatch):
        from app.modules.inspections.services import mission_service as ms
        agent, real_profile = uuid4(), uuid4()

        async def resolve(conn, uid):
            return ctx(sup=True)
        locked = []

        async def scoped(conn, c, mid, lock=False):
            locked.append(lock)
            return {"id": mid, "status": "planned", "entity_id": ENT,
                    "entity_location_id": SITE_A, "mission_date": date.today()}
        monkeypatch.setattr(ms.InspectionService, "resolve_inspector_context", resolve)
        monkeypatch.setattr(ms, "_scoped_mission", scoped)
        conn = FakeConn({"FROM agent_profiles": [
            {"id": real_profile, "user_id": agent, "entity_location_id": SITE_A, "is_active": True}]})
        with pytest.raises(FieldError) as e:
            await ms.MissionService.assign_agents(
                conn, uuid4(), uuid4(),
                [{"agent_id": agent, "agent_profile_id": uuid4(), "target_inspections": 5}],
            )
        assert e.value.code == "AGENT_PROFILE_MISMATCH"
        assert locked == [True]

    def test_assign_serialises_agent_day_and_recounts(self):
        src = _fn("modules/inspections/services/mission_service.py", "assign_agents")
        assert "pg_advisory_xact_lock" in src
        assert "SELECT count(*) FROM field_mission_agents WHERE mission_id = $1" in src
        assert "mission['agents_count']" not in src

    @pytest.mark.parametrize("name", ["get_mission", "update_mission", "assign_agents",
                                      "remove_agent", "update_agent_status", "complete_mission"])
    def test_every_mission_action_is_site_scoped(self, name):
        src = _fn("modules/inspections/services/mission_service.py", name)
        assert "_scoped_mission(conn, ctx, mission_id" in src
        assert "mission['entity_id'] != ctx['entity_id']" not in src


# ─── reconcile / dashboard / read ───────────────────────────────────

class TestSupervisorViews:
    def test_reconcile_list_and_validation_are_site_scoped(self):
        lst = _fn("modules/inspections/api/inspection_routes.py", "get_supervisor_reconciliation")
        assert "location_filter(ctx)" in lst
        # E3: per-payment validation is gone (410); field cash is counted
        # per drawer by a supervisor of the session's site.
        val = _fn("modules/inspections/api/inspection_routes.py", "validate_field_reconciliation")
        assert "CASH_FIELD_RECONCILE_MOVED" in val
        from app.modules.payments.services.cash_remittance_service import CashRemittanceService
        assert "sup.entity_location_id = cs.treasury_location_id" in CashRemittanceService.scope_sql("$2")

    def test_dashboard_lists_are_site_scoped(self):
        src = _fn(SVC, "get_supervisor_dashboard")
        assert "get_pending_seals(conn, entity_id, entity_location_id=site)" in src
        assert "entity_location_id=site" in src

    @pytest.mark.asyncio
    async def test_inspection_read_refused_for_supervisor_of_another_site(self, monkeypatch):
        from app.modules.inspections.api import inspection_routes as ir

        async def get_by_id(db, iid):
            return {"id": iid, "agent_id": uuid4(), "entity_id": ENT, "entity_location_id": SITE_B}

        async def resolve(db, uid):
            return ctx(sup=True)
        monkeypatch.setattr(ir.InspectionRepository, "get_by_id", get_by_id)
        monkeypatch.setattr(ir.InspectionService, "resolve_inspector_context", resolve)
        with pytest.raises(HTTPException) as e:
            await ir._authorize_inspection_read(None, uuid4(), SimpleNamespace(id=str(uuid4())))
        assert e.value.status_code == 403
        assert e.value.detail["error_code"] == "OTHER_SITE"
