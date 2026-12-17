"""
Phase 4b-1 — agent entity scope (BOLA) on /agent/service-requests.

Before: every route trusted the entity_code / request_id of the URL. A DGT
agent could list CNEDOGE_PASAPORTE requests, open a passport file and its
identity documents, decide on it, or validate its documents.

These tests pin:
- the AgentScope rules (entity + children / ministry, workflow fallback,
  admin bypass, fail-closed without profile, 404 for foreign ids);
- that every agent route taking an entity or an object id depends on the scope
  (static guard: a new route without it fails CI);
- the real route functions refuse a foreign object BEFORE touching anything else.
"""

import ast
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.agent_scope import AgentScope, resolve_agent_scope

APP = Path(__file__).resolve().parents[2] / "app"
AGENT_ROUTES = APP / "modules/service_requests/api/agent_routes.py"

DGT = AgentScope(uuid4(), False, frozenset({"DGT"}), frozenset({"CONDUCIR_RENOVACION", "CONDUCIR_NUEVO"}))
MINISTRY = AgentScope(uuid4(), False, frozenset({"MIN_COMERCIO"}), frozenset({"BUNDLE_PAYMENT"}))
CNEDOGE = AgentScope(uuid4(), False, frozenset({"CNEDOGE", "CNEDOGE_PASAPORTE", "CNEDOGE_RESIDENCIA"}),
                     frozenset({"PASAPORTE_NUEVO"}))
ADMIN = AgentScope(uuid4(), True, frozenset(), frozenset())
NOBODY = AgentScope(uuid4(), False, frozenset(), frozenset())

PASSPORT_REQUEST = {"entity_code": "CNEDOGE_PASAPORTE", "workflow_code": "PASAPORTE_DETERIORO"}
BUNDLE_REQUEST = {"entity_code": "TESORO", "workflow_code": "BUNDLE_PAYMENT"}


class FakeDb:
    """Records every query; answers the scope lookup with `row`."""

    def __init__(self, row=None):
        self.row = row
        self.calls = []

    async def fetchrow(self, sql, *args):
        self.calls.append(sql)
        return self.row

    async def fetch(self, sql, *args):  # pragma: no cover - must not be reached
        self.calls.append(sql)
        raise AssertionError("route went past the scope guard")

    fetchval = fetch
    execute = fetch


# ─── AgentScope rules ────────────────────────────────────────────────

def test_entity_scope_is_exact_and_bounded():
    assert DGT.allows_entity("DGT")
    assert not DGT.allows_entity("CNEDOGE_PASAPORTE")
    assert not DGT.allows_entity(None) and not DGT.allows_entity("")


@pytest.mark.parametrize("variant", ["dgt", "DGT ", " DGT", "Dgt"])
def test_no_parser_differential_between_check_and_query(variant):
    """The value checked is the value queried: a variant that the route's
    `WHERE code = $1` would not match must not pass the check either."""
    assert not DGT.allows_entity(variant)
    assert not DGT.allows_workflow(variant.replace("DGT", "CONDUCIR_NUEVO"))


def test_parent_entity_agent_sees_children():
    assert CNEDOGE.allows_entity("CNEDOGE_RESIDENCIA")


def test_admin_unrestricted_and_no_profile_fails_closed():
    assert ADMIN.allows_entity("ANY") and ADMIN.allows_request("X", "Y")
    assert not NOBODY.allows_entity("DGT")
    assert not NOBODY.allows_request("DGT", "CONDUCIR_RENOVACION")


def test_shared_workflow_keeps_ministry_access_to_bundle_requests():
    # Same rule as the entity list (workflow_code = ANY(entity workflows))
    assert MINISTRY.allows_request(**BUNDLE_REQUEST)
    assert not DGT.allows_request(**BUNDLE_REQUEST)


def test_require_entity_raises_403():
    with pytest.raises(HTTPException) as e:
        DGT.require_entity("CNEDOGE_PASAPORTE")
    assert e.value.status_code == 403
    DGT.require_entity("DGT")


def test_optional_entity_defaults_and_never_widens():
    assert ADMIN.require_entity_or_default(None) is None  # admin keeps global view
    assert DGT.require_entity_or_default(None) == "DGT"   # single entity → default
    with pytest.raises(HTTPException) as e:
        CNEDOGE.require_entity_or_default(None)           # ambiguous → must name one
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        DGT.require_entity_or_default("TESORO")
    assert e.value.status_code == 403
    with pytest.raises(HTTPException):
        NOBODY.require_entity_or_default(None)


@pytest.mark.asyncio
async def test_foreign_request_is_404_not_403():
    db = FakeDb(PASSPORT_REQUEST)
    with pytest.raises(HTTPException) as e:
        await DGT.require_request(db, uuid4())
    assert e.value.status_code == 404
    await CNEDOGE.require_request(FakeDb(PASSPORT_REQUEST), uuid4())


@pytest.mark.asyncio
async def test_unknown_or_malformed_id_is_404_without_500():
    with pytest.raises(HTTPException) as e:
        await DGT.require_request(FakeDb(None), uuid4())
    assert e.value.status_code == 404
    db = FakeDb(PASSPORT_REQUEST)
    with pytest.raises(HTTPException) as e:
        await CNEDOGE.require_request(db, "not-a-uuid'--")
    assert e.value.status_code == 404 and db.calls == []


@pytest.mark.asyncio
async def test_resolve_scope_admin_skips_query_and_agent_is_mapped():
    admin_user = SimpleNamespace(id=uuid4(), role="admin")
    db = FakeDb()
    scope = await resolve_agent_scope(db, admin_user)
    assert scope.is_admin and db.calls == []

    agent_user = SimpleNamespace(id=uuid4(), role=SimpleNamespace(value="agent"))
    db = FakeDb({"entity_codes": ["DGT"], "workflow_codes": ["CONDUCIR_NUEVO", None]})
    scope = await resolve_agent_scope(db, agent_user)
    assert not scope.is_admin
    assert scope.entity_codes == {"DGT"} and scope.workflow_codes == {"CONDUCIR_NUEVO"}


# ─── static guard: every scoped route depends on the scope ──────────

SCOPED_PARAMS = {"entity_code", "request_id", "document_id", "reservation_id", "booking"}


def _routes():
    tree = ast.parse(AGENT_ROUTES.read_text(encoding="utf-8"))
    for fn in tree.body:
        if isinstance(fn, ast.AsyncFunctionDef) and any(
            isinstance(d, ast.Call) and getattr(d.func, "attr", "") in {"get", "post", "put", "patch", "delete"}
            for d in fn.decorator_list
        ):
            yield fn


def test_every_agent_route_with_an_entity_or_object_id_is_scoped():
    unscoped = []
    for fn in _routes():
        args = {a.arg: a for a in fn.args.args + fn.args.kwonlyargs}
        if not SCOPED_PARAMS & set(args):
            continue
        dep = args.get("scope")
        body = ast.unparse(ast.Module(body=fn.body, type_ignores=[]))
        if dep is None or "get_agent_scope" not in ast.unparse(fn) or "scope.require" not in body:
            unscoped.append(f"{fn.name}:{fn.lineno}")
    assert not unscoped, f"agent routes without entity scope: {unscoped}"


def test_scope_guard_is_the_first_statement():
    """The check must run before any read or write of the object."""
    late = []
    for fn in _routes():
        if "scope" not in {a.arg for a in fn.args.args + fn.args.kwonlyargs}:
            continue
        body = fn.body[1:] if (isinstance(fn.body[0], ast.Expr)
                               and isinstance(fn.body[0].value, ast.Constant)) else fn.body
        if "scope.require" not in ast.unparse(body[0]):
            late.append(fn.name)
    assert not late, late


# ─── behaviour: real route functions refuse a foreign object ─────────

from app.modules.service_requests.api import agent_routes as ar  # noqa: E402


@pytest.mark.asyncio
@pytest.mark.parametrize("route, kwargs", [
    (ar.get_request_for_review, {"request_id": uuid4()}),
    (ar.get_request_history, {"request_id": uuid4()}),
    (ar.export_request_history, {"request_id": uuid4()}),
    (ar.mark_appointment_arrived, {"request_id": uuid4()}),
    (ar.validate_document, {"document_id": uuid4(), "body": None}),
    (ar.reject_document, {"document_id": uuid4(), "body": None}),
    (ar.get_appointment_detail, {"reservation_id": uuid4()}),
    (ar.cancel_appointment_by_reservation, {"reservation_id": uuid4()}),
])
async def test_dgt_agent_cannot_reach_a_passport_object(route, kwargs):
    db = FakeDb(PASSPORT_REQUEST)
    with pytest.raises(HTTPException) as e:
        await route(db=db, scope=DGT, **kwargs)
    assert e.value.status_code == 404
    assert len(db.calls) == 1  # only the scope lookup ran


@pytest.mark.asyncio
@pytest.mark.parametrize("route", [
    ar.get_entity_service_requests, ar.list_requests_with_history, ar.get_urgent_requests_widget,
    ar.get_today_appointments_list, ar.get_calendar_week_widget, ar.get_team_workload_widget,
])
async def test_dgt_agent_cannot_list_another_entity(route):
    db = FakeDb()
    with pytest.raises(HTTPException) as e:
        await route(entity_code="CNEDOGE_PASAPORTE", db=db, scope=DGT)
    assert e.value.status_code == 403 and db.calls == []


@pytest.mark.asyncio
async def test_workflow_override_cannot_escape_the_entity():
    db = FakeDb()
    with pytest.raises(HTTPException) as e:
        await ar.get_entity_service_requests(entity_code="DGT", workflow_code="PASAPORTE_NUEVO", db=db, scope=DGT)
    assert e.value.status_code == 403 and db.calls == []


@pytest.mark.asyncio
async def test_history_statistics_rejects_foreign_workflows():
    db = FakeDb()
    with pytest.raises(HTTPException) as e:
        await ar.get_history_statistics(entity_code="DGT", workflow_codes=["PASAPORTE_NUEVO"], db=db, scope=DGT)
    assert e.value.status_code == 403 and db.calls == []


@pytest.mark.asyncio
async def test_queue_without_entity_no_longer_means_every_entity():
    with pytest.raises(HTTPException) as e:
        await ar.get_queue(entity_code="TESORO", db=FakeDb(), scope=DGT)
    assert e.value.status_code == 403


# ─── fail-closed filters (an entity without workflows never means "all") ──

def _fn_src(name):
    tree = ast.parse(AGENT_ROUTES.read_text(encoding="utf-8"))
    return next(ast.unparse(n) for n in tree.body if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


@pytest.mark.parametrize("name", ["get_queue_stats", "get_entity_service_requests", "get_escalations_widget"])
def test_entity_without_workflows_falls_back_to_entity_code_filter(name):
    assert "sr.entity_code = $" in _fn_src(name)


def test_history_statistics_never_spans_every_entity():
    src = _fn_src("get_history_statistics")
    assert "$1::text[] IS NULL" not in src  # the former "no filter" branch
    assert "AND sr.entity_code = $1" in src
