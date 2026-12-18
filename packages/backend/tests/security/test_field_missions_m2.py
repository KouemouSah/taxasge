"""
Phase M2 — field missions process: cancellation, seal lift, "my mission",
stale cleanup, completion rules and signature evidence.

Each block pins one rule decided on 2026-12-18:
- an inspection is cancelled by its agent (fresh, nothing at stake) or by a
  supervisor in scope with a reason; never with a live payment or once a
  seal is proposed; the (agent, company, day) slot is freed;
- a seal is lifted by a supervisor in scope: free when the notice debt is
  settled, else with a justification; the licence gets back its pre-seal
  status unless another seal holds it; the registry shows 'closed';
- an agent starts / ends their own mission day; ending is refused while
  one of their inspections is open;
- a mission is not completed over open inspections unless a supervisor
  forces it with a reason; pending field cash is a warning;
- a daily job (advisory lock) auto-cancels clean stale inspections and
  flags the others, completes or flags stale missions;
- the completion result is recomputed from the live obligations;
- the signature evidence has its own column, never inside notes.

No database: pure functions, fake connections and source checks. The live
behaviour was verified in a rolled-back transaction on taxasge-dev.
"""

import ast
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from app.modules.inspections.services import field_scope as fs
from app.modules.inspections.services.field_scope import (
    FieldConflictError,
    FieldError,
    FieldScopeError,
)

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
MIGRATION = (ROOT / "database" / "migrations" / "350_field_missions_process.sql").read_text(
    encoding="utf-8")
SVC = "modules/inspections/services/inspection_service.py"
MSVC = "modules/inspections/services/mission_service.py"


def _src(rel: str) -> str:
    return (APP / rel).read_text(encoding="utf-8")


def _fn(rel: str, name: str) -> str:
    tree = ast.parse(_src(rel))
    node = next(
        n for n in ast.walk(tree)
        if isinstance(n, (ast.AsyncFunctionDef, ast.FunctionDef)) and n.name == name
    )
    return ast.unparse(node)


ENT = uuid4()
SITE_A, SITE_B = uuid4(), uuid4()


def ctx(sup=False, site=SITE_A, main=False):
    return {
        "entity_id": ENT, "entity_location_id": site, "entity_code": "TESORO",
        "is_main_office": main, "is_supervisor": sup, "city_id": uuid4(),
    }


class FakeConn:
    """Minimal asyncpg stand-in: answers by SQL fragment, records queries."""

    def __init__(self, answers=None):
        self.answers = answers or {}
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

    def updates(self):
        return [q for q in self.queries if q.lstrip().upper().startswith("UPDATE")]


def _patch(monkeypatch, mod, insp, c):
    async def resolve(conn, uid):
        return c

    async def get_by_id(conn, iid):
        return dict(insp)

    async def audit(*a, **k):
        return None
    monkeypatch.setattr(mod.InspectionService, "resolve_inspector_context", resolve)
    monkeypatch.setattr(mod.InspectionRepository, "get_by_id", get_by_id)
    monkeypatch.setattr(mod, "_log_audit", audit)


def _insp(**kw):
    base = {"id": uuid4(), "agent_id": uuid4(), "entity_id": ENT,
            "entity_location_id": SITE_A, "status": "in_progress",
            "license_id": uuid4(), "company_id": uuid4(), "mission_id": None,
            "payment_collected": False, "mise_en_demeure_issued": False}
    base.update(kw)
    return base


# ─── b) cancellation ────────────────────────────────────────────────

class TestCancel:
    def _conn(self, insp, live_payment=None):
        return FakeConn({
            "SELECT license_id FROM field_inspections": {"license_id": insp["license_id"]},
            "UPDATE field_inspections": {"id": insp["id"]},
            "FROM service_payments": live_payment,
        })

    @pytest.mark.asyncio
    async def test_owner_cancels_a_fresh_inspection_without_reason(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as mod
        insp = _insp()
        _patch(monkeypatch, mod, insp, ctx())
        conn = self._conn(insp)
        await mod.InspectionService.cancel_inspection(conn, insp["id"], insp["agent_id"])
        assert any("status = 'cancelled'" in q for q in conn.updates())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("over,live,user_is_owner,sup,reason,exc,code", [
        ({}, None, False, False, None, FieldScopeError, "INSPECTION_NOT_OWNER"),
        ({}, None, False, True, "short", FieldError, "REASON_REQUIRED"),
        ({"status": "seal_proposed"}, None, True, False, None,
         FieldConflictError, "INSPECTION_NOT_CANCELLABLE"),
        ({"status": "completed"}, None, True, True, "motivo largo suficiente",
         FieldConflictError, "INSPECTION_NOT_CANCELLABLE"),
        ({"payment_collected": True}, None, True, False, None,
         FieldConflictError, "INSPECTION_HAS_PAYMENT"),
        ({}, 1, True, False, None, FieldConflictError, "INSPECTION_HAS_PAYMENT"),
        ({"status": "mise_en_demeure", "mise_en_demeure_issued": True}, None, True, False,
         "motivo largo suficiente", FieldScopeError, "INSPECTION_CANCEL_SUPERVISOR"),
        ({"entity_location_id": SITE_B}, None, False, True, "motivo largo suficiente",
         FieldScopeError, "OTHER_SITE"),
    ])
    async def test_refused(self, monkeypatch, over, live, user_is_owner, sup, reason, exc, code):
        from app.modules.inspections.services import inspection_service as mod
        insp = _insp(**over)
        _patch(monkeypatch, mod, insp, ctx(sup=sup))
        conn = self._conn(insp, live)
        user = insp["agent_id"] if user_is_owner else uuid4()
        with pytest.raises(exc) as e:
            await mod.InspectionService.cancel_inspection(conn, insp["id"], user, reason)
        assert e.value.code == code
        assert not conn.updates()

    @pytest.mark.asyncio
    async def test_supervisor_withdraws_a_notice_with_reason(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as mod
        insp = _insp(status="mise_en_demeure", mise_en_demeure_issued=True)
        _patch(monkeypatch, mod, insp, ctx(sup=True))
        conn = self._conn(insp)
        await mod.InspectionService.cancel_inspection(
            conn, insp["id"], uuid4(), "Empresa cerrada definitivamente")
        upd = conn.updates()[0]
        assert "mise_en_demeure_issued = CASE" in upd

    def test_lock_order_and_conditional_update(self):
        src = _fn(SVC, "cancel_inspection")
        assert src.index("FROM commercial_licenses WHERE id = $1 FOR UPDATE") < \
            src.index("FROM field_inspections WHERE id = $1 FOR UPDATE")
        assert "WHERE id = $1 AND status IN ('in_progress', 'mise_en_demeure')" in src
        assert "update_agent_actual_inspections" in src
        assert "INSPECTION_CANCELLED" in src

    def test_slot_freed_by_partial_unique_index(self):
        assert "DROP CONSTRAINT IF EXISTS uq_inspection_agent_company_day" in MIGRATION
        assert "WHERE status <> 'cancelled'" in MIGRATION

    def test_route_guarded(self):
        src = _src("modules/inspections/api/inspection_routes.py")
        assert '"/{inspection_id}/cancel"' in src
        seg = src[src.index('"/{inspection_id}/cancel"'):][:900]
        assert 'permission_required("inspection.create")' in seg


# ─── f) seal lift ───────────────────────────────────────────────────

class TestSealLift:
    def _insp(self, **kw):
        return _insp(status="seal_approved", seal_applied=True,
                     seal_reason="non_paiement_apres_med",
                     mise_en_demeure_obligations=[str(uuid4())],
                     seal_license_previous_status="open", seal_lifted_at=None, **kw)

    def _conn(self, insp, unpaid=0, licence_status="suspended", other_seal=None):
        return FakeConn({
            "SELECT license_id FROM field_inspections": {"license_id": insp["license_id"]},
            "FROM commercial_licenses WHERE id = $1 FOR UPDATE":
                {"id": insp["license_id"], "status": licence_status},
            "FROM license_obligations": unpaid,
            "UPDATE field_inspections": {"id": insp["id"]},
            "id <> $2": other_seal,
            "FROM user_company_roles": None,
        })

    def _patch_counters(self, monkeypatch):
        from app.modules.fiscal_services.services.license_service import LicenseService

        async def counters(conn, lid, uid):
            return {"status": "open"}
        monkeypatch.setattr(LicenseService, "update_license_counters", counters)

    @pytest.mark.asyncio
    async def test_settled_debt_lifts_without_reason_and_restores(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as mod
        insp = self._insp()
        _patch(monkeypatch, mod, insp, ctx(sup=True))
        self._patch_counters(monkeypatch)
        conn = self._conn(insp, unpaid=0)
        await mod.InspectionService.lift_seal(conn, insp["id"], uuid4())
        assert any("seal_applied = false" in q for q in conn.updates())
        assert any("UPDATE commercial_licenses SET status = $2" in q for q in conn.updates())
        assert any("'license_reactivated'" in q for q in conn.queries)

    @pytest.mark.asyncio
    async def test_other_active_seal_keeps_the_licence_suspended(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as mod
        insp = self._insp()
        _patch(monkeypatch, mod, insp, ctx(sup=True))
        self._patch_counters(monkeypatch)
        conn = self._conn(insp, other_seal=1)
        await mod.InspectionService.lift_seal(conn, insp["id"], uuid4(), "Pago acordado y firmado")
        assert not any("UPDATE commercial_licenses" in q for q in conn.updates())

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sup,over,unpaid,reason,exc,code", [
        (False, {}, 0, "motivo largo suficiente", FieldScopeError, "INSPECTION_NOT_OWNER"),
        (True, {}, 2, None, FieldError, "SEAL_LIFT_REASON_REQUIRED"),
        (True, {"seal_reason": "activite_illegale"}, 0, "corto",
         FieldError, "SEAL_LIFT_REASON_REQUIRED"),
        (True, {"status": "seal_proposed"}, 0, "motivo largo suficiente",
         FieldConflictError, "SEAL_NOT_APPLIED"),
        (True, {"entity_location_id": SITE_B}, 0, "motivo largo suficiente",
         FieldScopeError, "OTHER_SITE"),
    ])
    async def test_refused(self, monkeypatch, sup, over, unpaid, reason, exc, code):
        from app.modules.inspections.services import inspection_service as mod
        insp = self._insp()
        insp.update(over)
        _patch(monkeypatch, mod, insp, ctx(sup=sup))
        conn = self._conn(insp, unpaid=unpaid)
        with pytest.raises(exc) as e:
            await mod.InspectionService.lift_seal(conn, insp["id"], uuid4(), reason)
        assert e.value.code == code
        assert not conn.updates()

    @pytest.mark.asyncio
    async def test_already_lifted_refused(self, monkeypatch):
        from app.modules.inspections.services import inspection_service as mod
        insp = self._insp()
        insp["seal_lifted_at"] = "2026-12-18T10:00:00"
        _patch(monkeypatch, mod, insp, ctx(sup=True))
        with pytest.raises(FieldConflictError) as e:
            await mod.InspectionService.lift_seal(self._conn(insp), insp["id"], uuid4(), "x" * 20)
        assert e.value.code == "SEAL_NOT_APPLIED"

    def test_lock_order_and_counters(self):
        src = _fn(SVC, "lift_seal")
        assert src.index("FROM commercial_licenses WHERE id = $1 FOR UPDATE") < \
            src.index("FROM field_inspections WHERE id = $1 FOR UPDATE")
        assert "seal_lifted_at IS NULL" in src
        assert "update_license_counters" in src
        assert "EventType.SEAL_LIFTED" in src

    def test_event_template_push_and_migration(self):
        from app.core.events.event_types import EventType
        from app.modules.communications.handlers.notification_handler import (
            EVENT_NOTIFICATION_MAP, _TEMPLATE_TO_PUSH_TYPE,
        )
        assert EventType.SEAL_LIFTED.value == "inspection.seal.lifted"
        assert EVENT_NOTIFICATION_MAP[EventType.SEAL_LIFTED].template_code == "seal_lifted"
        assert _TEMPLATE_TO_PUSH_TYPE["seal_lifted"] == "SEAL_LIFTED"
        assert "'seal_lifted'" in MIGRATION
        assert "'license_reactivated'" in MIGRATION     # compliance event CHECK

    def test_route_guarded(self):
        src = _src("modules/inspections/api/inspection_routes.py")
        assert '"/{inspection_id}/seal/lift"' in src
        seg = src[src.index('"/{inspection_id}/seal/lift"'):][:900]
        assert 'permission_required("inspection.seal_approve")' in seg

    def test_registry_shows_closed(self):
        src = _src("modules/shared/services/document_registry.py")
        assert "fi.seal_lifted_at" in src
        assert 'view["state"] = "closed"' in src


# ─── a) my mission ─────────────────────────────────────────────────

class TestMyMission:
    def _row(self, status="assigned", mstatus="planned", day=None):
        return {"id": uuid4(), "status": status, "mission_status": mstatus,
                "mission_date": day or date.today()}

    async def _run(self, monkeypatch, row, new, open_count=0):
        from app.modules.inspections.services import mission_service as mod

        async def audit(*a, **k):
            return None

        async def sync(conn, mid):
            return None
        monkeypatch.setattr(mod, "_log_audit", audit)
        monkeypatch.setattr(mod.MissionRepository, "update_agent_actual_inspections", sync)
        conn = FakeConn({"FROM field_mission_agents fma": row,
                         "FROM field_inspections": open_count})
        res = await mod.MissionService.update_my_status(conn, uuid4(), uuid4(), new)
        return conn, res

    @pytest.mark.asyncio
    async def test_start_today_opens_the_planned_mission(self, monkeypatch):
        conn, res = await self._run(monkeypatch, self._row(), "active")
        assert res["my_status"] == "active"
        assert any("SET status = 'in_progress'" in q for q in conn.updates())

    @pytest.mark.asyncio
    async def test_finish_when_nothing_open(self, monkeypatch):
        conn, res = await self._run(
            monkeypatch, self._row("active", "in_progress"), "completed")
        assert res["my_status"] == "completed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("row,new,open_count,exc,code", [
        (None, "active", 0, FieldScopeError, "MISSION_NOT_ASSIGNED"),
        ({"mstatus": "completed"}, "active", 0, FieldConflictError, "MISSION_NOT_ACTIVE"),
        ({}, "completed", 0, FieldConflictError, "AGENT_STATUS_TRANSITION"),
        ({"status": "completed"}, "active", 0, FieldConflictError, "AGENT_STATUS_TRANSITION"),
        ({"day": date.today() + timedelta(days=1)}, "active", 0,
         FieldConflictError, "MISSION_NOT_ACTIVE"),
        ({"status": "active", "mstatus": "in_progress"}, "completed", 2,
         FieldConflictError, "MISSION_OPEN_INSPECTIONS"),
    ])
    async def test_refused(self, monkeypatch, row, new, open_count, exc, code):
        r = None if row is None else self._row(**row)
        with pytest.raises(exc) as e:
            await self._run(monkeypatch, r, new, open_count)
        assert e.value.code == code

    def test_routes_before_id_routes_and_guarded(self):
        src = _src("modules/inspections/api/mission_routes.py")
        assert src.index('"/mine"') < src.index('"/{mission_id}"')
        assert '"/mine/{mission_id}/status"' in src
        for path in ('"/mine"', '"/mine/{mission_id}/status"'):
            seg = src[src.index(path):][:700]
            assert 'permission_required("inspection.view_own")' in seg, path

    def test_status_model_is_closed(self):
        from pydantic import ValidationError
        from app.modules.inspections.models.mission import MyMissionStatusUpdate
        assert MyMissionStatusUpdate(status="active").status == "active"
        with pytest.raises(ValidationError):
            MyMissionStatusUpdate(status="absent")


# ─── d) mission completion ─────────────────────────────────────────

class TestMissionCompletion:
    def test_open_inspections_block_unless_forced(self):
        src = _fn(MSVC, "complete_mission")
        assert "MISSION_OPEN_INSPECTIONS" in src
        assert "open_inspections" in src
        assert "REASON_REQUIRED" in src
        assert "forced_completion_reason" in src
        assert "mission.completed_forced" in src

    def test_pending_cash_is_only_a_warning(self):
        src = _fn(MSVC, "complete_mission")
        assert "pending_field_cash_for_mission" in src
        assert "warnings" in src

    def test_request_model(self):
        from app.modules.inspections.models.mission import MissionCompleteRequest
        m = MissionCompleteRequest(force=True, force_reason="Agente enfermo, cierre")
        assert m.force and m.force_reason

    def test_error_carries_the_list(self):
        err = FieldConflictError("MISSION_OPEN_INSPECTIONS",
                                 extra={"open_inspections": [{"inspection_id": "x"}]})
        http = fs.to_http(err, "fr")
        assert http.status_code == 409
        # main.py flattens dict details: these keys reach the client top-level
        assert http.detail["error_code"] == "MISSION_OPEN_INSPECTIONS"
        assert http.detail["open_inspections"] == [{"inspection_id": "x"}]
        assert http.detail["message_fr"] and http.detail["message_en"]


# ─── e) live completion result + g) signature evidence ─────────────

class TestResultAndSignature:
    @pytest.mark.parametrize("activity,unpaid,expected", [
        (True, 0, "conforme"),
        (None, 0, "conforme"),
        (False, 0, "non_conforme"),
        (True, 1, "non_conforme"),
        (True, None, "conforme"),
    ])
    def test_completion_result(self, activity, unpaid, expected):
        from app.modules.inspections.services.inspection_service import completion_result
        assert completion_result(activity, unpaid) == expected

    def test_completion_recomputes_from_live_obligations(self):
        src = _fn(SVC, "complete_inspection")
        assert "obligation_stats" in src
        assert "completion_result" in src

    def test_overdue_plan_instalment_counts_as_unpaid(self):
        src = _fn(SVC, "obligation_stats")
        assert "license_payment_plans" in src
        assert "'overdue'" in src
        assert "entity" in src                    # scoped to the agent entity

    def test_signature_hash_is_deterministic_and_full(self):
        from app.modules.inspections.services.inspection_service import signature_hash
        at = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
        a = signature_hash("data:image/png;base64,AAA", "u1", at)
        assert a == signature_hash("data:image/png;base64,AAA", "u1", at)
        assert len(a) == 64
        assert a != signature_hash("data:image/png;base64,AAB", "u1", at)
        assert a != signature_hash("data:image/png;base64,AAA", "u2", at)

    def test_signature_stored_in_its_own_column_not_notes(self):
        src = _fn(SVC, "update_inspection")
        assert "signature_hash" in src and "signature_signed_at" in src
        assert "[SIG_HASH" not in src
        from app.modules.inspections.repositories.inspection_repository import (
            InspectionRepository,
        )
        assert {"signature_hash", "signature_signed_at"} <= set(
            InspectionRepository.UPDATABLE_COLUMNS)

    def test_migration_backfills_legacy_hashes(self):
        assert "signature_hash" in MIGRATION and "[SIG_HASH:" in MIGRATION


# ─── c) stale cleanup ──────────────────────────────────────────────

class TestCleanup:
    def test_auto_cancel_only_when_nothing_at_stake(self):
        src = _fn(MSVC, "run_stale_cleanup")
        auto = src[src.index("'stale_auto'"):src.index("RETURNING fi.id, fi.mission_id")]
        for guard in ("payment_collected", "mise_en_demeure_issued",
                      "seal_proposed_at IS NULL", "service_payments"):
            assert guard in auto, guard

    def test_flags_are_set_once(self):
        src = _fn(MSVC, "run_stale_cleanup")
        assert "fi.stale_flagged_at IS NULL" in src
        assert "fm.stale_flagged_at IS NULL" in src
        assert "FOR UPDATE SKIP LOCKED" in src

    def test_rules_are_configurable(self):
        src = _fn(MSVC, "run_stale_cleanup")
        assert "FIELD_INSPECTION_STALE_DAYS" in src
        assert "FIELD_MISSION_STALE_GRACE_DAYS" in src
        assert "'FIELD_INSPECTION_STALE_DAYS'" in MIGRATION
        assert "'FIELD_MISSION_STALE_GRACE_DAYS'" in MIGRATION

    def test_scheduler_daily_under_advisory_lock(self):
        src = _src("core/scheduler.py")
        job = _fn("core/scheduler.py", "_mission_stale_cleanup")
        assert "pg_try_advisory_xact_lock" in job or "pg_try_advisory_lock" in job
        assert "field-stale-cleanup" in job
        assert "run_stale_cleanup" in job
        reg = src[src.index('"mission-stale-cleanup"'):][:200]
        assert "SCHEDULER_DAILY_INTERVAL" in reg

    @pytest.mark.asyncio
    async def test_empty_run_returns_zero_stats(self, monkeypatch):
        from app.modules.inspections.services import mission_service as mod
        conn = FakeConn({"FROM system_rules": None})
        stats = await mod.MissionService.run_stale_cleanup(conn, date(2026, 12, 18))
        notify = stats.pop("_notify")
        assert all(v == 0 for v in stats.values())
        assert set(notify) == {"missions_cancelled", "inspections_flagged", "missions_flagged"}


# ─── migration hygiene ─────────────────────────────────────────────

class TestMigration:
    def test_idempotent_constructs(self):
        assert "ADD COLUMN IF NOT EXISTS" in MIGRATION
        assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_inspection_agent_company_day" in MIGRATION
        assert "ON CONFLICT" in MIGRATION and "WHERE NOT EXISTS" in MIGRATION

    def test_new_codes_have_three_languages(self):
        for code in ("INSPECTION_NOT_CANCELLABLE", "INSPECTION_HAS_PAYMENT",
                     "INSPECTION_CANCEL_SUPERVISOR", "REASON_REQUIRED",
                     "MISSION_OPEN_INSPECTIONS", "AGENT_STATUS_TRANSITION",
                     "SEAL_NOT_APPLIED", "SEAL_LIFT_REASON_REQUIRED"):
            msgs = fs.FIELD_ERROR_MESSAGES[code]
            assert len(msgs) == 3 and all(m.strip() for m in msgs), code
