"""
Phase 4b-3 — supervisor auto-grant and agent-profile scope (2026-12-17).

- PermissionService handed every active supervisor 78-100 permissions never
  granted in the database: the whole `agent.*` prefix (agent.create → invite
  an ADMIN account, privilege escalation) and every permission of any module
  the role touched (fiscal_service.create/delete, company.delete,
  payment.refund, webhook.create — the SSRF vector of the 2026-12-14 incident,
  treasury.view_all).
- /agents/profiles* returned every entity's agents to any supervisor; the
  alerts dashboard aggregated all entities; the LLM admin assistant read all
  entities' data.
"""

import ast
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.agent_scope import AgentScope
from app.modules.permissions.services.permission_service import supervisor_auto_grants

APP = Path(__file__).resolve().parents[2] / "app"
ROUTES = APP / "modules/agents/api/profile_routes.py"

DGT = AgentScope(uuid4(), False, frozenset({"DGT"}), frozenset({"CONDUCIR_NUEVO"}))
ADMIN = AgentScope(uuid4(), True, frozenset(), frozenset())


# ─── supervisor auto-grant ──────────────────────────────────────────

TESORO_MODULES = ["agent", "assignment", "company", "dashboard", "fiscal_service", "inspection",
                  "payment", "reports", "service_request", "treasury", "webhook"]


@pytest.mark.parametrize("perm", [
    "agent.create", "agent.update", "agent.deactivate", "agent.reactivate",
    "webhook.create", "webhook.delete", "payment.refund", "payment.create",
    "fiscal_service.create", "fiscal_service.delete", "fiscal_service.bulk_update",
    "company.delete", "treasury.view_all", "admin.manage_user",
])
def test_supervisor_is_not_auto_granted_administration(perm):
    assert supervisor_auto_grants(perm, TESORO_MODULES, has_entity=True) is False


@pytest.mark.parametrize("perm", [
    "agent.view_team", "agent.rebalance_workload", "assignment.reassign", "dashboard.view",
    "escalations.view", "reports.view", "rules.view", "stats.view", "workload.view",
])
def test_supervisor_keeps_generic_supervision(perm):
    assert supervisor_auto_grants(perm, [], has_entity=False) is True


def test_service_request_module_expands_only_when_the_role_has_it():
    assert supervisor_auto_grants("service_request.approve", ["service_request"], False) is True
    assert supervisor_auto_grants("service_request.approve", ["company"], False) is False


def test_entity_prefixes_need_an_entity():
    assert supervisor_auto_grants("service_requests.view", [], has_entity=True) is True
    assert supervisor_auto_grants("service_requests.view", [], has_entity=False) is False


def test_permission_service_delegates_to_the_rule():
    src = (APP / "modules/permissions/services/permission_service.py").read_text(encoding="utf-8")
    assert "generic_prefixes" not in src
    assert "return supervisor_auto_grants(" in src


# ─── agent profile scope ────────────────────────────────────────────

class Rows:
    def __init__(self, row=None):
        self.row, self.calls = row, []

    async def fetchrow(self, sql, *a):
        self.calls.append((sql, a))
        return self.row(sql, *a) if callable(self.row) else self.row


@pytest.mark.asyncio
async def test_profile_in_own_entity_is_allowed():
    from app.modules.agents.api.profile_routes import _require_profile_in_scope
    await _require_profile_in_scope(Rows({"code": "DGT"}), DGT, profile_id=str(uuid4()))


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [{"code": "CNEDOGE_PASAPORTE"}, {"code": None}, None])
async def test_foreign_missing_or_entityless_profile_is_404(row):
    from app.modules.agents.api.profile_routes import _require_profile_in_scope
    with pytest.raises(HTTPException) as e:
        await _require_profile_in_scope(Rows(row), DGT, user_id=str(uuid4()))
    assert e.value.status_code == 404


@pytest.mark.asyncio
async def test_malformed_id_is_404_without_query():
    from app.modules.agents.api.profile_routes import _require_profile_in_scope
    db = Rows({"code": "DGT"})
    with pytest.raises(HTTPException) as e:
        await _require_profile_in_scope(db, DGT, profile_id="1 OR 1=1")
    assert e.value.status_code == 404 and db.calls == []


@pytest.mark.asyncio
async def test_admin_is_not_restricted():
    from app.modules.agents.api.profile_routes import _require_profile_in_scope
    db = Rows(None)
    await _require_profile_in_scope(db, ADMIN, profile_id=str(uuid4()))
    assert db.calls == []


def _routes():
    tree = ast.parse(ROUTES.read_text(encoding="utf-8"))
    return {n.name: n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)}


@pytest.mark.parametrize("name", [
    "get_profile", "get_profile_neighbors", "get_profile_by_user",
    "get_profile_workload", "update_profile_workload", "get_profile_performance",
])
def test_object_routes_check_scope_before_reading(name):
    fn = _routes()[name]
    src = ast.unparse(fn)
    assert "scope: AgentScope=Depends(get_agent_scope)" in src
    guard = src.index("_require_profile_in_scope(")
    for read in ("profile_repository.", "workload_repository.", "db.fetchrow(query"):
        if read in src:
            assert guard < src.index(read), f"{name}: {read} before the scope check"


@pytest.mark.parametrize("name", [
    "list_profiles", "list_supervisors", "list_available_by_ministry",
    "list_available_by_entity", "get_alerts_dashboard",
])
def test_list_routes_are_scoped(name):
    src = ast.unparse(_routes()[name])
    assert "get_agent_scope" in src
    assert "_scoped_entity_codes(scope)" in src or "scope.allows_entity" in src


@pytest.mark.asyncio
async def test_list_profiles_rejects_foreign_entity_filter():
    from app.modules.agents.api import profile_routes as r
    with pytest.raises(HTTPException) as e:
        await r.list_profiles(entity_code="CNEDOGE_PASAPORTE", current_user=None, _perm=None,
                              db=Rows(), scope=DGT, agent_type=None, is_supervisor=None,
                              ministry_id=None, entity_id=None, entity_location_id=None,
                              agent_category=None, availability=None, is_active=None,
                              search=None, sort_by=None, sort_order="desc", page=1, page_size=50)
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_list_profiles_passes_scope_to_repository(monkeypatch):
    from app.modules.agents.api import profile_routes as r
    seen = {}

    async def list_agents(db, filters):
        seen["codes"] = filters.entity_codes
        return [], 0

    monkeypatch.setattr(r.profile_repository, "list_agents", list_agents)
    db = Rows({"active": 0, "supervisors": 0, "ministry": 0, "entity": 0})
    await r.list_profiles(entity_code=None, current_user=None, _perm=None, db=db, scope=DGT,
                          agent_type=None, is_supervisor=None, ministry_id=None, entity_id=None,
                          entity_location_id=None, agent_category=None, availability=None,
                          is_active=None, search=None, sort_by=None, sort_order="desc",
                          page=1, page_size=50)
    assert seen["codes"] == ["DGT"]
    stats_sql, stats_args = db.calls[-1]
    assert "ANY($1::text[])" in stats_sql and stats_args == (["DGT"],)


@pytest.mark.asyncio
async def test_list_agents_sql_filters_on_scope():
    from app.modules.agents.models.agent_profile import AgentListFilters
    from app.modules.agents.repositories.agent_profile_repository import AgentProfileRepository

    captured = []

    class Conn:
        async def fetch(self, sql, *a):
            captured.append((sql, a))
            return []

        async def fetchval(self, sql, *a):
            captured.append((sql, a))
            return 0

    await AgentProfileRepository().list_agents(Conn(), AgentListFilters(entity_codes=["DGT"]))
    assert any("e.code = ANY(" in sql and ["DGT"] in list(args) for sql, args in captured)


@pytest.mark.asyncio
async def test_alerts_dashboard_is_scoped_and_cached_per_scope(monkeypatch):
    from app.modules.agents.api import profile_routes as r

    class Cache:
        def __init__(self):
            self.keys = []

        async def get(self, key):
            self.keys.append(key)
            return None

        async def set(self, key, value, ttl=None):
            self.keys.append(key)

    cache, seen = Cache(), {}

    async def dashboard(db, entity_codes=None):
        seen["codes"] = entity_codes
        return {}

    monkeypatch.setattr(r, "get_cache", lambda: cache)
    monkeypatch.setattr(r.workload_repository, "get_admin_alerts_dashboard", dashboard)
    await r.get_alerts_dashboard(current_user=None, db=None, _=None, scope=DGT)
    assert seen["codes"] == ["DGT"]
    assert cache.keys and all(k.endswith(":DGT") for k in cache.keys)


def test_alerts_sql_filters_every_section():
    src = (APP / "modules/agents/repositories/workload_repository.py").read_text(encoding="utf-8")
    start = src.index("async def get_admin_alerts_dashboard")
    nxt = src.find("\n    async def ", start + 10)
    body = src[start:nxt if nxt != -1 else len(src)]
    assert body.count("$1::text[] IS NULL OR e.code = ANY($1::text[])") == 3
    assert body.count("$1::text[] IS NULL OR sp.entity_code = ANY($1::text[])") == 2


@pytest.mark.asyncio
async def test_admin_assistant_refuses_supervisors_before_any_work(monkeypatch):
    from app.modules.agents.api import profile_routes as r

    async def boom(*a, **k):
        raise AssertionError("rate limit / LLM reached")

    monkeypatch.setattr("app.core.cache.check_rate_limit", boom)
    req = r.AdminAssistantRequest(question="¿quién está sobrecargado?")
    with pytest.raises(HTTPException) as e:
        await r.admin_assistant_query(request=req, current_user=SimpleNamespace(id="x"),
                                      db=None, _=None, scope=DGT)
    assert e.value.status_code == 403
