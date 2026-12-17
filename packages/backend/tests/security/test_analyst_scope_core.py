"""
Phase B — AI analyst scope, budget and routing (core + entity/decision tools).

Treasury and supervisor tools have their own files
(test_analyst_scope_treasury.py / test_analyst_scope_supervisor.py).

No database and no Vertex: a fake connection records every (sql, args) pair
and a fake cache backs the budget counter.
"""

import inspect
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.modules.shared.services import agent_decision_tools as dec
from app.modules.shared.services import analyst_budget
from app.modules.shared.services import entity_agent_tools as ent
from app.modules.shared.services.analyst_scope import (
    AnalystScope,
    ScopeDenied,
    require_workflow,
    resolve_analyst_scope,
    scope_of,
)
from app.modules.shared.services.base_analyst_service import (
    BaseAnalystService,
    strip_scope_kwargs,
)

BACKEND = Path(__file__).resolve().parents[2]
SITE = "11111111-1111-1111-1111-111111111111"
USER = "33333333-3333-3333-3333-333333333333"
SCOPED = AnalystScope(user_id=USER, is_admin=False, entity_codes=("DGT",), location_id=SITE)
MAIN = AnalystScope(user_id=USER, is_admin=False, entity_codes=("CNEDOGE", "CNEDOGE_PASAPORTE"))
ADMIN = AnalystScope(user_id=USER, is_admin=True)


class Row(dict):
    def __missing__(self, key):
        return 0


class FakeConn:
    def __init__(self, workflows=("DGT_LICENCIA",), row=None):
        self.calls = []
        self.workflows = workflows
        self.row = Row() if row is None else row

    async def fetch(self, sql, *args):
        self.calls.append((sql, list(args)))
        if "jsonb_array_elements_text" in sql:
            return [Row(wf=w) for w in self.workflows]
        return []

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, list(args)))
        return self.row

    async def fetchval(self, sql, *args):
        self.calls.append((sql, list(args)))
        return 0


def _max_placeholder(sql: str) -> int:
    nums = [int(n) for n in re.findall(r"\$(\d+)", sql)]
    return max(nums) if nums else 0


def _assert_bound(conn: FakeConn):
    for sql, args in conn.calls:
        assert _max_placeholder(sql) == len(args), (sql, args)


ENTITY_ARGS = {
    "search_requests": {"query": "SR-2026-00001"},
    "get_request_detail": {"request_reference": "SR-2026-00001"},
    "get_pending_queue": {},
    "get_document_status": {"request_reference": "SR-2026-00001"},
    "check_tariff": {"workflow_code": "DGT_LICENCIA"},
    "get_appointment_slots": {},
    "get_citizen_history": {"nif": "123456"},
    "get_workflow_steps": {"workflow_code": "DGT_LICENCIA"},
    "get_entity_stats": {"days": 7},
    "get_sla_countdown": {},
}

DECISION_ARGS = {
    "ai_decision_support": {"reference": "SR-2026-00001"},
    "assess_request_risk": {"reference": "SR-2026-00001"},
    "find_similar_cases": {"workflow_code": "DGT_LICENCIA"},
    "summarize_request": {"reference": "SR-2026-00001"},
    "predict_sla_risk": {},
    "suggest_reassignment": {"reference": "SR-2026-00001"},
    "get_system_health": {},
    "optimize_workload": {},
}


@pytest.fixture(autouse=True)
def _no_llm(monkeypatch):
    async def fake(_ctx, _prompt):
        return "analysis"
    monkeypatch.setattr(dec, "_llm_analyze", fake)


# ── AnalystScope ──────────────────────────────────────────────────────────

def test_non_admin_scope_cannot_be_empty():
    with pytest.raises(ScopeDenied):
        AnalystScope(user_id=USER, is_admin=False, entity_codes=())


def test_scope_clauses_bind_every_value():
    sql, params = SCOPED.request_clause("sr", 2)
    assert sql == " AND sr.entity_code = ANY($3::text[]) AND sr.entity_location_id = $4::uuid"
    assert params == [["DGT"], SITE]
    sql, params = SCOPED.payment_clause("sp", 0)
    assert "ap_site.id" in sql and "user_id" not in sql
    assert params == [["DGT"], SITE]
    assert ADMIN.request_clause("sr", 0) == ("", [])
    assert MAIN.site_clause("x.loc", 0) == ("", [])


def test_cache_key_differs_per_scope():
    keys = {SCOPED.cache_key, MAIN.cache_key, ADMIN.cache_key,
            AnalystScope(user_id="other", is_admin=False, entity_codes=("DGT",)).cache_key}
    assert len(keys) == 4


def test_scope_of_rejects_missing_or_forged_scope():
    with pytest.raises(ScopeDenied):
        scope_of({})
    with pytest.raises(ScopeDenied):
        scope_of({"_scope": {"is_admin": True}})
    assert scope_of({"_scope": SCOPED}) is SCOPED


class ProfileConn:
    def __init__(self, row):
        self.row = row

    async def fetchrow(self, sql, *args):
        return self.row


@pytest.mark.asyncio
async def test_resolve_scope_rules():
    assert (await resolve_analyst_scope(ProfileConn(None), USER, "admin")).is_admin
    assert await resolve_analyst_scope(ProfileConn(None), USER, "agent") is None
    no_site = {"entity_code": "DGT", "entity_location_id": None, "is_main_office": False, "child_codes": []}
    assert await resolve_analyst_scope(ProfileConn(no_site), USER, "agent") is None
    main = {"entity_code": "CNEDOGE", "entity_location_id": SITE, "is_main_office": True,
            "child_codes": ["CNEDOGE_PASAPORTE"]}
    s = await resolve_analyst_scope(ProfileConn(main), USER, "agent")
    assert s.entity_codes == ("CNEDOGE", "CNEDOGE_PASAPORTE") and s.location_id is None
    sat = dict(main, is_main_office=False)
    assert (await resolve_analyst_scope(ProfileConn(sat), USER, "agent")).location_id == SITE


@pytest.mark.asyncio
async def test_permission_holders_are_not_admin():
    """Only users.role admin is global — roles such as super_admin's agents or
    supervisors holding agent.view/treasury.view_all resolve to their entity."""
    row = {"entity_code": "TESORO", "entity_location_id": SITE, "is_main_office": True, "child_codes": []}
    s = await resolve_analyst_scope(ProfileConn(row), USER, "agent")
    assert not s.is_admin and s.entity_codes == ("TESORO",)


@pytest.mark.asyncio
async def test_require_workflow_reads_db():
    conn = FakeConn(workflows=("DGT_LICENCIA",))
    assert await require_workflow(conn, SCOPED, "DGT_LICENCIA") == "DGT_LICENCIA"
    with pytest.raises(ScopeDenied):
        await require_workflow(conn, SCOPED, "PASAPORTE_NUEVO")
    with pytest.raises(ScopeDenied):
        await require_workflow(conn, SCOPED, "")
    assert await require_workflow(FakeConn(workflows=()), ADMIN, "ANY") == "ANY"


# ── base service: scope injection ─────────────────────────────────────────

def test_scope_is_injected_by_server_and_stripped_from_model_args():
    kw = BaseAnalystService._build_entity_kwargs({"scope": SCOPED, "entity_code": "DGT"})
    assert kw["_scope"] is SCOPED
    assert "_scope" not in BaseAnalystService._build_entity_kwargs({"scope": {"forged": 1}})
    assert strip_scope_kwargs({"_scope": ADMIN, "workflow_codes": ["X"], "days": 3}) == {"days": 3}


# ── entity agent tools ────────────────────────────────────────────────────

def test_entity_tool_table_is_complete():
    assert set(ENTITY_ARGS) == set(ent.ENTITY_AGENT_FUNCTION_MAP)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(ENTITY_ARGS))
async def test_entity_tool_fails_closed(name):
    conn = FakeConn()
    with pytest.raises(ScopeDenied):
        await ent.ENTITY_AGENT_FUNCTION_MAP[name](conn, _entity_code="DGT", **ENTITY_ARGS[name])
    assert conn.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(ENTITY_ARGS))
async def test_entity_tool_carries_scope(name):
    conn = FakeConn()
    await ent.ENTITY_AGENT_FUNCTION_MAP[name](conn, _scope=SCOPED, **ENTITY_ARGS[name])
    _assert_bound(conn)
    scoped_tables = ("service_requests", "agent_work_queue", "appointment_slot_configs")
    for sql, args in conn.calls:
        if any(t in sql for t in scoped_tables):
            assert ["DGT"] in args, (name, sql)
            assert SITE in args, (name, sql)
    for sql, _ in conn.calls:
        assert "reference ILIKE" not in sql and "document_number ILIKE" not in sql


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(ENTITY_ARGS))
async def test_entity_tool_admin_has_no_entity_param(name):
    conn = FakeConn()
    await ent.ENTITY_AGENT_FUNCTION_MAP[name](conn, _scope=ADMIN, **ENTITY_ARGS[name])
    _assert_bound(conn)
    assert all(["DGT"] not in args for _, args in conn.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["check_tariff", "get_workflow_steps"])
async def test_entity_tool_refuses_foreign_workflow(name):
    conn = FakeConn(workflows=("DGT_LICENCIA",))
    with pytest.raises(ScopeDenied):
        await ent.ENTITY_AGENT_FUNCTION_MAP[name](conn, _scope=SCOPED, workflow_code="PASAPORTE_NUEVO")


@pytest.mark.asyncio
async def test_check_tariff_uses_real_columns():
    conn = FakeConn()
    await ent.check_tariff(conn, _scope=SCOPED, workflow_code="DGT_LICENCIA")
    sql = next(s for s, _ in conn.calls if "FROM workflow_tariffs" in s)
    for missing in ("base_amount", "tariff_code", "calculation_method"):
        assert missing not in sql


# ── decision tools ────────────────────────────────────────────────────────

def test_decision_tool_table_is_complete():
    assert set(DECISION_ARGS) == set(dec.DECISION_FUNCTION_MAP)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(DECISION_ARGS))
async def test_decision_tool_fails_closed(name):
    conn = FakeConn()
    with pytest.raises(ScopeDenied):
        await dec.DECISION_FUNCTION_MAP[name](conn, entity_code="DGT", **DECISION_ARGS[name])
    assert conn.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(set(DECISION_ARGS) - {"get_system_health", "optimize_workload"}))
async def test_decision_tool_carries_scope(name):
    conn = FakeConn()
    await dec.DECISION_FUNCTION_MAP[name](conn, _scope=SCOPED, **DECISION_ARGS[name])
    _assert_bound(conn)
    for sql, args in conn.calls:
        assert "ILIKE" not in sql, (name, sql)
        if "FROM service_requests" in sql or "FROM agent_profiles" in sql:
            assert ["DGT"] in args, (name, sql)
            assert SITE in args, (name, sql)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_system_health", "optimize_workload"])
async def test_system_wide_tools_are_admin_only(name):
    conn = FakeConn()
    with pytest.raises(ScopeDenied):
        await dec.DECISION_FUNCTION_MAP[name](conn, _scope=SCOPED)
    assert conn.calls == []
    await dec.DECISION_FUNCTION_MAP[name](FakeConn(), _scope=ADMIN)


@pytest.mark.asyncio
async def test_decision_tool_unknown_reference_stays_unknown():
    conn = FakeConn(row=None)
    conn.row = None
    out = await dec.ai_decision_support(conn, _scope=SCOPED, reference="SR-OTHER")
    assert "error" in out and len(conn.calls) == 1


def test_model_cannot_pass_entity_code_to_decision_tools():
    src = inspect.getsource(dec)
    assert 'kwargs.get("entity_code"' not in src
    assert '"entity_code": {"type"' not in src


# ── budget / kill switch ──────────────────────────────────────────────────

class FakeCache:
    def __init__(self, fail=False):
        self.n = {}
        self.fail = fail

    async def incr(self, key, amount=1):
        if self.fail:
            return 0
        self.n[key] = self.n.get(key, 0) + amount
        return self.n[key]

    async def expire(self, key, ttl):
        return True


@pytest.mark.asyncio
async def test_budget_is_per_user_and_fail_closed(monkeypatch):
    cache = FakeCache()
    monkeypatch.setattr(analyst_budget, "get_cache", lambda: cache)
    monkeypatch.setattr(analyst_budget, "_daily_limit", lambda: 2)
    assert await analyst_budget.consume_llm_budget(None) is False
    assert await analyst_budget.consume_llm_budget("u1") is True
    assert await analyst_budget.consume_llm_budget("u1") is True
    assert await analyst_budget.consume_llm_budget("u1") is False
    assert await analyst_budget.consume_llm_budget("u2") is True
    monkeypatch.setattr(analyst_budget, "get_cache", lambda: FakeCache(fail=True))
    assert await analyst_budget.consume_llm_budget("u3") is False


@pytest.mark.asyncio
async def test_nested_llm_call_without_user_is_refused(monkeypatch):
    monkeypatch.setattr(analyst_budget, "get_cache", lambda: FakeCache())
    assert analyst_budget.current_analyst_user.get() is None
    assert await analyst_budget.consume_nested_llm_budget() is False


def test_decision_llm_calls_are_metered():
    module_src = (BACKEND / "app/modules/shared/services/agent_decision_tools.py").read_text(encoding="utf-8")
    assert "if not await consume_nested_llm_budget():" in module_src


def test_analyst_disabled_by_default():
    from app.config import Settings
    assert Settings.model_fields["ANALYST_ENABLED"].default is False


# ── routes ────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_route_kill_switch_and_admin_rule(monkeypatch):
    from app.modules.agents.api import analyst_routes as r

    user = SimpleNamespace(id=USER, role="agent")
    monkeypatch.setattr(r, "analyst_enabled", lambda: False)
    with pytest.raises(HTTPException) as exc:
        await r._resolve_caller(ProfileConn(None), user)
    assert exc.value.status_code == 503

    monkeypatch.setattr(r, "analyst_enabled", lambda: True)
    with pytest.raises(HTTPException) as exc:
        await r._resolve_caller(ProfileConn(None), user)
    assert exc.value.status_code == 404  # no profile → no fallback to admin

    _, scope, ctx = await r._resolve_caller(ProfileConn(None), SimpleNamespace(id=USER, role="admin"))
    assert scope.is_admin and ctx["agent_type"] == "admin"


def test_route_sources_have_no_privileged_fallback():
    routes = (BACKEND / "app/modules/agents/api/analyst_routes.py").read_text(encoding="utf-8")
    assert "_resolve_admin_agent" not in routes
    assert "p.name = 'agent.view'" not in routes
    assert '"scope": scope' in routes
    assert "scope.cache_key" in routes
    admin_routes = (BACKEND / "app/modules/service_requests/api/admin_routes.py").read_text(encoding="utf-8")
    assert '"/treasury/analyst/ask"' not in admin_routes
    assert '"/treasury/analyst/briefing"' not in admin_routes


# ── registry: tool groups ─────────────────────────────────────────────────

def test_supervisor_tool_groups_follow_entity_workflows():
    from app.modules.shared.services.tool_registry import supervisor_tool_groups
    assert supervisor_tool_groups({"workflow_codes": ["BUNDLE_PAYMENT"]}) == set()
    assert supervisor_tool_groups({"workflow_codes": ["PASAPORTE_NUEVO"]}) == {"appointment"}
    assert "license" in supervisor_tool_groups({"workflow_codes": ["LICENCIA_COMERCIAL"]})
    assert supervisor_tool_groups({}) == set()


def test_disabled_group_is_absent_from_dispatch_map():
    from app.modules.shared.services.dynamic_analyst_service import DynamicAnalystService
    svc = DynamicAnalystService("supervisor", {"workflow_codes": ["BUNDLE_PAYMENT"]})
    fmap = svc._get_function_map()
    assert "get_license_stats" not in fmap and "get_appointment_stats" not in fmap
    svc = DynamicAnalystService("supervisor", {"workflow_codes": ["LICENCIA_COMERCIAL"]})
    assert "get_license_stats" in svc._get_function_map()


# ── migration 343 ─────────────────────────────────────────────────────────

def test_migration_343_grants_are_role_scoped():
    sql = (BACKEND / "database/migrations/343_analyst_and_review_permissions.sql").read_text(encoding="utf-8")
    assert "'analyst.ask'" in sql and "'queue.review'" in sql
    assert "r.code NOT IN ('agent_tesoro', 'supervisor_tesoro')" in sql
    assert "admin." not in sql.split("-- ====", 2)[-1].split("WITH wanted", 1)[1]
    assert "WHERE NOT EXISTS" in sql  # idempotent
