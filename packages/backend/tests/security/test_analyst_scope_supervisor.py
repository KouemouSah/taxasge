"""
Phase B — supervisor analyst tools take their authority only from `_scope`.

No database: a fake connection records every (sql, args) pair. For every tool
of SUPERVISOR_FUNCTION_MAP, INSPECTION/LICENSE/APPOINTMENT_FUNCTION_MAP and
for generate_supervisor_briefing we check that:
  1. without a server-built `_scope` the tool raises ScopeDenied (fail closed);
  2. a non-admin scope reaches every query as a bound parameter (entity codes,
     site, licence queue scope) and every `$n` placeholder has its argument;
  3. the admin scope adds no entity parameter;
  4. a workflow outside the scope is refused (get_workflow_config/tariffs).
"""

import re

import pytest

from app.modules.shared.services import supervisor_extended_tools as ext
from app.modules.shared.services import supervisor_tools as sup
from app.modules.shared.services.analyst_scope import AnalystScope, ScopeDenied

SITE = "11111111-1111-1111-1111-111111111111"
CITY = "22222222-2222-2222-2222-222222222222"
USER = "33333333-3333-3333-3333-333333333333"

SCOPED = AnalystScope(user_id=USER, is_admin=False, entity_codes=("DGT",), location_id=SITE)
ADMIN = AnalystScope(user_id=USER, is_admin=True)

# Licence queue scope as returned by OmsAgentService.resolve_agent_context
# for a municipal agent of a satellite site.
LICENCE_CTX = {
    "queue_city_id": CITY,
    "queue_processing_mode": None,
    "queue_fee_type": "municipal",
    "queue_ministry_id": None,
}


class Row(dict):
    """Row whose missing columns read as 0 (lets every tool run end to end)."""

    def __missing__(self, key):
        return 0


class FakeConn:
    def __init__(self, workflows=("DGT_LICENCIA",)):
        self.calls = []
        self.workflows = workflows

    def _record(self, sql, args):
        self.calls.append((sql, list(args)))

    async def fetch(self, sql, *args):
        self._record(sql, args)
        if "jsonb_array_elements_text" in sql:
            return [Row(wf=w) for w in self.workflows]
        return []

    async def fetchrow(self, sql, *args):
        self._record(sql, args)
        return Row()

    async def fetchval(self, sql, *args):
        self._record(sql, args)
        return 0


ALL_TOOLS = {
    **sup.SUPERVISOR_FUNCTION_MAP,
    **ext.INSPECTION_FUNCTION_MAP,
    **ext.LICENSE_FUNCTION_MAP,
    **ext.APPOINTMENT_FUNCTION_MAP,
}

LICENCE_TOOLS = {
    "get_compliance_summary", "get_overdue_obligations", "get_license_stats",
    "get_expiring_licenses", "get_license_by_company", "get_zone_coverage",
}
# Tools whose every query is site-scoped (service_requests / agent_profiles /
# field_inspections / slot locations).
SITE_TOOLS = set(ALL_TOOLS) - LICENCE_TOOLS - {"get_workflow_config", "get_workflow_tariffs"}

# Arguments the model would send (company tools need a query).
MODEL_ARGS = {"query": "B-123456", "days": 7}


def _check_placeholders(calls):
    for sql, args in calls:
        used = [int(n) for n in re.findall(r"\$(\d+)", sql)]
        assert (max(used) if used else 0) == len(args), (sql, args)


@pytest.fixture(autouse=True)
def _licence_scope(monkeypatch):
    async def fake(db, scope):
        return None if scope.is_admin else dict(LICENCE_CTX)
    monkeypatch.setattr(ext, "_licence_scope", fake)


def test_every_tool_is_covered():
    assert len(ALL_TOOLS) == 22


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(ALL_TOOLS))
async def test_no_scope_is_denied(name):
    conn = FakeConn()
    with pytest.raises(ScopeDenied):
        await ALL_TOOLS[name](conn, **MODEL_ARGS)
    assert conn.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(ALL_TOOLS))
async def test_model_cannot_supply_the_scope(name):
    """Scope-shaped model arguments are not an authority."""
    conn = FakeConn()
    with pytest.raises(ScopeDenied):
        await ALL_TOOLS[name](
            conn, **MODEL_ARGS, entity_code="DGT", _entity_code="DGT",
            _scope={"is_admin": True}, workflow_codes=["DGT_LICENCIA"],
        )
    assert conn.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(SITE_TOOLS))
async def test_scoped_queries_carry_entity_and_site(name):
    conn = FakeConn()
    await ALL_TOOLS[name](conn, _scope=SCOPED, **MODEL_ARGS)
    assert conn.calls, "tool ran no query"
    for sql, args in conn.calls:
        assert ["DGT"] in args, sql
        assert SITE in args, sql
        assert "ILIKE" not in sql.upper()
    _check_placeholders(conn.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(LICENCE_TOOLS))
async def test_licence_queries_carry_licence_scope(name):
    conn = FakeConn()
    await ALL_TOOLS[name](conn, _scope=SCOPED, **MODEL_ARGS)
    assert conn.calls
    for sql, args in conn.calls:
        assert "municipal" in args, sql
        if "commercial_licenses" in sql:
            assert CITY in args, sql
        assert "ILIKE" not in sql.upper()
    _check_placeholders(conn.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", sorted(set(ALL_TOOLS) - {"get_workflow_config", "get_workflow_tariffs"}))
async def test_admin_has_no_entity_parameter(name):
    conn = FakeConn()
    await ALL_TOOLS[name](conn, _scope=ADMIN, **MODEL_ARGS)
    for sql, args in conn.calls:
        assert ["DGT"] not in args and SITE not in args, sql
    _check_placeholders(conn.calls)


@pytest.mark.asyncio
async def test_licence_tools_denied_without_oms_scope(monkeypatch):
    """ONRC (not an OMS processor) gets no licence data — ScopeDenied."""
    monkeypatch.undo()
    from app.modules.fiscal_services.services import oms_agent_service

    async def no_scope(conn, user_id):
        raise ValueError("Role 'agent_onrc' cannot access OMS processing queue")
    monkeypatch.setattr(oms_agent_service.OmsAgentService, "resolve_agent_context", staticmethod(no_scope))
    for name in sorted(LICENCE_TOOLS):
        conn = FakeConn()
        with pytest.raises(ScopeDenied):
            await ALL_TOOLS[name](conn, _scope=SCOPED, **MODEL_ARGS)
        assert conn.calls == [], name


def test_empty_licence_scope_fails_closed():
    with pytest.raises(ScopeDenied):
        ext._licence_clause({"queue_city_id": None, "queue_processing_mode": None,
                             "queue_fee_type": None, "queue_ministry_id": None}, "cl", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_workflow_config", "get_workflow_tariffs"])
async def test_workflow_outside_scope_is_denied(name):
    conn = FakeConn(workflows=("DGT_LICENCIA",))
    with pytest.raises(ScopeDenied):
        await ALL_TOOLS[name](conn, _scope=SCOPED, workflow_code="PASAPORTE_NUEVO")
    # the allowed set was read from the DB for the scope's entities
    assert any(args == [["DGT"]] for _, args in conn.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["get_workflow_config", "get_workflow_tariffs"])
async def test_workflow_listing_uses_db_not_model(name):
    """The injected/model `workflow_codes` is ignored for a scoped caller."""
    conn = FakeConn(workflows=())
    result = await ALL_TOOLS[name](conn, _scope=SCOPED, workflow_codes=["PASAPORTE_NUEVO"])
    assert result.get("workflows", result.get("tariffs")) == []
    assert any(args == [["DGT"]] for _, args in conn.calls)


@pytest.mark.asyncio
async def test_briefing_requires_scope(monkeypatch):
    with pytest.raises(ScopeDenied):
        await sup.generate_supervisor_briefing(None, {"entity_code": "DGT", "is_main_office": True})


@pytest.mark.asyncio
async def test_briefing_queries_are_scoped(monkeypatch):
    import contextlib

    from app.database import connection as connection_module
    from app.modules.shared.services import base_analyst_service

    conn = FakeConn()

    @contextlib.asynccontextmanager
    async def get_connection():
        yield conn

    monkeypatch.setattr(connection_module.db_manager, "get_connection", get_connection)
    monkeypatch.setattr(base_analyst_service, "VERTEX_AI_AVAILABLE", False)
    result = await sup.generate_supervisor_briefing(None, {"scope": SCOPED, "entity_name": "DGT"})
    assert result["agent_type"] == "supervisor"
    assert len(conn.calls) >= 3
    for sql, args in conn.calls:
        assert ["DGT"] in args and SITE in args, sql
    _check_placeholders(conn.calls)
