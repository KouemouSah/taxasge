"""Supervisor authorization and scope (P8-3).

Route functions are called directly with the database mocked; the SQL itself
runs against Postgres in tests/integration/db/test_supervision_scope.py.
Pinned here:
  * escalation decisions need a supervisor (the permissions alone let a plain
    agent holding queue.complete decide an escalation);
  * four-eyes: whoever escalated never handles that escalation, refused under
    the row lock by the transition service (403 ERR_OWN_ESCALATION);
  * the entity scope is app/core/agent_scope's for every supervisor route,
    fail closed (empty scope = nothing, never "no filter");
  * targets: in the supervisor's scope AND able to open the request;
  * the dead-letter retry checks the outbox row (it looked the outbox id up in
    agent_work_queue: every non-admin retry answered 404);
  * bulk reassign needs the workload-management permission, not the read one.
"""

import ast
import inspect
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.core import agent_scope
from app.core.agent_scope import AgentScope
from app.core.errors import ErrorCode, TranslatedException
from app.modules.assignment.api import supervisor_routes as sr_routes
from app.modules.service_requests.services import request_transitions as rt

pytestmark = pytest.mark.asyncio

ROUTES = Path(sr_routes.__file__)


def _user(role="agent"):
    return SimpleNamespace(id=str(uuid4()), role=role, email="sup@test.invalid")


def _sup(*, admin=False, supervisor=True, entities=("CNEDOGE",), workflows=("PASAPORTE_NUEVO",),
         entity_ids=None):
    scope = AgentScope(uuid4(), admin, frozenset(() if admin else entities),
                       frozenset(() if admin else workflows))
    ids = None if admin else (entity_ids if entity_ids is not None else [uuid4() for _ in entities])
    return sr_routes.Supervision(scope, {"is_supervisor": supervisor}, ids)


def _locked(**over):
    base = dict(id=uuid4(), reference="SR-1", status="UNDER_REVIEW", workflow_code="PASAPORTE_NUEVO",
                entity_code="CNEDOGE", entity_location_id=None, user_id=uuid4(), assigned_to=None,
                escalated=True, escalated_by=None, batch_id=None, cita_date=None, form_data={})
    base.update(over)
    return rt.LockedRequest(**base)


# ─── Supervision: SQL fragments and keys ────────────────────────────────────

def test_admin_scope_adds_no_filter():
    params = []
    sup = _sup(admin=True)
    assert sup.request_condition("sr", params) == "TRUE"
    assert sup.agent_condition("ap", params) == "TRUE"
    assert params == [] and sup.workflow_codes is None and sup.cache_key == "admin"


def test_scoped_request_condition_is_entity_or_workflow():
    params = ["first"]
    sql = _sup(entities=("B", "A"), workflows=("W2", "W1")).request_condition("sr", params)
    assert sql == "(sr.entity_code = ANY($2::text[]) OR sr.workflow_code = ANY($3::text[]))"
    assert params == ["first", ["A", "B"], ["W1", "W2"]]


def test_empty_scope_filters_everything_out():
    """A non-admin without an agent profile has an empty scope: the condition
    still applies (arrays empty) instead of disappearing."""
    sup = _sup(entities=(), workflows=(), entity_ids=[])
    params = []
    assert "ANY($1::text[])" in sup.request_condition("sr", params)
    assert params == [[], []]
    params = []
    assert sup.agent_condition("ap", params) == "ap.entity_id = ANY($1::uuid[])"
    assert params == [[]]
    assert sup.workflow_codes == []


def test_site_supervisor_is_held_to_the_site():
    site = str(uuid4())
    sup = sr_routes.Supervision(AgentScope(uuid4(), False, frozenset({"DGT"}), frozenset({"W"})),
                                {"is_supervisor": True}, [uuid4()], site)
    params = []
    assert sup.request_condition("sr", params).endswith(" AND sr.entity_location_id = $3::uuid")
    assert params[2] == site
    params = []
    assert sup.agent_condition("ap", params).endswith(" AND ap.entity_location_id = $2::uuid")
    assert sup.allows_site(site) and not sup.allows_site(uuid4()) and not sup.allows_site(None)
    assert sup.allows_agent_site(site) and not sup.allows_agent_site(uuid4())
    # an agent without a site may receive a file of the site, not be read from it
    assert not sup.allows_agent_site(None) and sup.allows_agent_site(None, as_target=True)
    anywhere = _sup()
    assert anywhere.allows_site(None) and anywhere.allows_agent_site(uuid4())


async def test_site_supervisor_gets_404_on_another_site_request():
    site = str(uuid4())
    sup = sr_routes.Supervision(AgentScope(uuid4(), False, frozenset({"DGT"}), frozenset()),
                                {"is_supervisor": True}, [uuid4()], site)
    db = SimpleNamespace(fetchrow=AsyncMock(return_value={"entity_code": "DGT", "workflow_code": "X",
                                                          "entity_location_id": uuid4()}))
    with pytest.raises(HTTPException) as exc:
        await sup.require_request(db, uuid4())
    assert exc.value.status_code == 404
    db.fetchrow = AsyncMock(return_value={"entity_code": "DGT", "workflow_code": "X",
                                          "entity_location_id": site})
    await sup.require_request(db, uuid4())


async def test_target_bound_to_another_site_cannot_take_the_file():
    target = rt.AgentRef(profile_id=uuid4(), user_id=uuid4(), name="Bea")
    db = SimpleNamespace(fetchrow=AsyncMock(return_value={
        "entity_code": "DGT", "workflow_code": "W", "entity_location_id": uuid4(),
        "agent_location_id": uuid4()}))
    resolve = AsyncMock()
    with patch.object(agent_scope, "resolve_agent_scope_by_user_id", resolve):
        assert await sr_routes.target_handles_request(db, target, uuid4()) is False
    resolve.assert_not_awaited()


def test_city_site_rule_fails_closed_in_the_single_resolver():
    """Every route (dashboard, agents, balance, Supervision) goes through
    _get_effective_location_id: no site never means every site there."""
    for code in ("AYUNTAMIENTO", "CAMARA_COMERCIO"):
        ctx = {"entity_code": code, "entity_location_id": None, "is_main_office": True}
        assert sr_routes._get_effective_location_id(ctx) == sr_routes._NO_SITE
        assert sr_routes._get_effective_location_id(ctx, explicit_location_id=str(uuid4())) == sr_routes._NO_SITE
    assert sr_routes._get_effective_location_id(dict(sr_routes._ADMIN_CTX)) is None


async def test_city_supervisor_without_a_site_sees_nothing():
    """AYUNTAMIENTO is a city jurisdiction: no site must never mean every site."""
    ctx = {"is_supervisor": True, "entity_code": "AYUNTAMIENTO", "entity_location_id": None,
           "is_main_office": False}
    db = SimpleNamespace(fetch=AsyncMock(return_value=[{"id": uuid4()}]))
    scope = AgentScope(uuid4(), False, frozenset({"AYUNTAMIENTO"}), frozenset())
    with patch.object(sr_routes, "resolve_agent_scope", AsyncMock(return_value=scope)), \
            patch.object(sr_routes, "get_agent_context", AsyncMock(return_value=ctx)):
        sup = await sr_routes.resolve_supervision(db, _user())
    assert sup.location_id == sr_routes._NO_SITE
    assert not sup.allows_site(None) and not sup.allows_site(uuid4())


def test_cache_key_differs_per_scope():
    assert _sup(entities=("DGT",)).cache_key != _sup(entities=("TESORO", "MIN_HACIENDA")).cache_key
    assert _sup(entities=("A", "B")).cache_key == _sup(entities=("B", "A")).cache_key
    assert _sup(entities=()).cache_key != "admin"


def test_require_supervisor():
    _sup(admin=True, supervisor=False).require_supervisor()
    _sup().require_supervisor()
    with pytest.raises(TranslatedException) as exc:
        _sup(supervisor=False).require_supervisor()
    assert exc.value.status_code == 403 and exc.value.error_code is ErrorCode.SUPERVISOR_REQUIRED


async def test_require_agent_out_of_scope_is_not_found():
    db = SimpleNamespace(fetchrow=AsyncMock(return_value={"entity_code": "DGT", "entity_location_id": None}))
    with pytest.raises(TranslatedException) as exc:
        await _sup(entities=("CNEDOGE",)).require_agent(db, uuid4())
    assert exc.value.status_code == 404 and exc.value.error_code is ErrorCode.AGENT_NOT_FOUND
    db.fetchrow = AsyncMock(return_value=None)  # inactive / unknown
    with pytest.raises(TranslatedException):
        await _sup(admin=True).require_agent(db, uuid4())


async def test_require_request_skipped_for_admin_only():
    db = SimpleNamespace(fetchrow=AsyncMock(return_value={"entity_code": "DGT", "workflow_code": "X"}))
    await _sup(admin=True).require_request(db, uuid4())
    db.fetchrow.assert_not_awaited()
    with pytest.raises(HTTPException) as exc:
        await _sup().require_request(db, uuid4())
    assert exc.value.status_code == 404


async def test_resolve_supervision_profile_less_user_has_empty_scope():
    db = SimpleNamespace(
        fetchrow=AsyncMock(side_effect=[{"entity_codes": [], "workflow_codes": []}, None]),
        fetch=AsyncMock(return_value=[]),
    )
    sup = await sr_routes.resolve_supervision(db, _user())
    assert not sup.is_admin and not sup.is_supervisor and sup.entity_ids == []


# ─── four-eyes in the transition service ────────────────────────────────────

async def test_escalator_cannot_handle_own_escalation():
    me = uuid4()
    with pytest.raises(rt.TransitionError) as exc:
        await rt._check_escalation_handler(_Conn(), _locked(escalated_by=me), me)
    assert exc.value.code == "own_escalation" and exc.value.http_status == 403
    await rt._check_escalation_handler(_Conn(), _locked(escalated_by=uuid4()), me)
    await rt._check_escalation_handler(_Conn(), _locked(escalated_by=None), me)
    await rt._check_escalation_handler(_Conn(), _locked(escalated_by=me), None)  # system actor


async def test_re_escalation_keeps_the_first_escalator_barred():
    """A escalated, it expired unhandled, B re-escalated: escalated_by is B,
    yet A (history) may not decide it either."""
    a, b = uuid4(), uuid4()
    sr = _locked(escalated=True, escalated_by=b)
    with pytest.raises(rt.TransitionError) as exc:
        await rt._check_escalation_handler(_Conn(a), sr, a)
    assert exc.value.code == "own_escalation"
    await rt._check_escalation_handler(_Conn(a), sr, uuid4())


def test_own_escalation_is_a_translated_403():
    err = rt.http_error(rt.TransitionError("own_escalation", "x", 403))
    assert isinstance(err, TranslatedException) and err.status_code == 403
    assert err.error_code is ErrorCode.OWN_ESCALATION


def test_decide_and_assign_check_four_eyes_under_the_lock():
    """Checked after lock_request (TOCTOU-safe): supervisor decisions, agent
    decisions (escalation expired unhandled) and every assignment."""
    decide = inspect.getsource(rt.decide)
    first = decide.index("_check_escalation_handler(")
    assert decide.index("lock_request(") < first
    assert decide.count("_check_escalation_handler(") == 2  # supervisor and agent branches
    assign = inspect.getsource(rt.assign)
    assert assign.index("lock_request(") < assign.index("_check_escalation_handler(")


class _Conn:
    """History of unhandled escalators."""
    def __init__(self, *escalators):
        self.escalators = escalators

    async def fetch(self, sql, *args):
        assert "action = 'escalated'" in sql and "NOT EXISTS" in sql
        return [{"performed_by": e} for e in self.escalators]


async def test_expired_escalation_still_bars_its_escalator():
    """After an SLA expiry escalated_by is NULL; the history still names the
    escalator, who may neither act (403) nor get the file back from an
    automatic move (409). Another person may give it back."""
    esc, other = uuid4(), uuid4()
    sr = _locked(escalated=False, escalated_by=None)
    with pytest.raises(rt.TransitionError) as exc:
        await rt._check_escalation_handler(_Conn(esc), sr, esc)
    assert exc.value.code == "own_escalation" and exc.value.http_status == 403
    for actor, automatic in ((None, False), (other, True)):
        with pytest.raises(rt.TransitionError) as exc:
            await rt._check_escalation_handler(_Conn(esc), sr, actor, esc, automatic=automatic)
        assert exc.value.code == "escalator_excluded" and exc.value.http_status == 409
    await rt._check_escalation_handler(_Conn(esc), sr, other, esc)      # a person takes charge
    await rt._check_escalation_handler(_Conn(), sr, esc, esc)            # resolved / never escalated


def test_workload_rebalance_is_never_taking_charge():
    assert "rebalanced" not in rt._ESCALATION_HANDLED_ACTIONS
    assert "automatic=reason == \"workload_imbalance\"" in inspect.getsource(rt.assign)


# ─── escalation routes: supervisor + scope before any transition ────────────

DECISIONS = [
    ("supervisor_approve", dict(request_data=sr_routes.SupervisorApproveRequest(notes="ok"),
                                background_tasks=BackgroundTasks())),
    ("supervisor_reject", dict(request_data=sr_routes.SupervisorRejectRequest(rejection_reason="forged papers"),
                               background_tasks=BackgroundTasks())),
    ("resolve_escalation", dict(request_data=sr_routes.ResolveEscalationRequest(resolution_notes="see notes"))),
    ("assign_escalation", dict(agent_id=None)),
]


@pytest.mark.parametrize("name,kwargs", DECISIONS, ids=[d[0] for d in DECISIONS])
async def test_plain_agent_cannot_handle_escalations(name, kwargs):
    decide, assign, back = AsyncMock(), AsyncMock(), AsyncMock()
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup(supervisor=False))), \
         patch.object(rt, "decide", decide), patch.object(rt, "assign", assign), \
         patch.object(rt, "return_to_escalator", back):
        with pytest.raises(TranslatedException) as exc:
            await getattr(sr_routes, name)(queue_id=uuid4(), current_user=_user(), db=SimpleNamespace(),
                                           _=None, **kwargs)
    assert exc.value.status_code == 403 and exc.value.error_code is ErrorCode.SUPERVISOR_REQUIRED
    for m in (decide, assign, back):
        m.assert_not_awaited()


@pytest.mark.parametrize("name,kwargs", DECISIONS, ids=[d[0] for d in DECISIONS])
async def test_out_of_scope_escalation_is_404(name, kwargs):
    decide = AsyncMock()
    db = SimpleNamespace(fetchrow=AsyncMock(return_value={"entity_code": "DGT", "workflow_code": "CONDUCIR_NUEVO"}))
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())), \
         patch.object(rt, "decide", decide):
        with pytest.raises(HTTPException) as exc:
            await getattr(sr_routes, name)(queue_id=uuid4(), current_user=_user(), db=db, _=None, **kwargs)
    assert exc.value.status_code == 404
    decide.assert_not_awaited()


async def test_assign_to_an_agent_who_cannot_open_the_request_is_409():
    target = rt.AgentRef(profile_id=uuid4(), user_id=uuid4(), name="Bea")
    assign = AsyncMock()
    db = SimpleNamespace(fetchrow=AsyncMock(side_effect=[
        {"entity_code": "CNEDOGE", "workflow_code": "PASAPORTE_NUEVO", "entity_location_id": None},
        {"entity_code": "CNEDOGE", "entity_location_id": None},          # target in scope
        {"entity_code": "CNEDOGE", "workflow_code": "PASAPORTE_NUEVO",   # target_handles_request
         "entity_location_id": None, "agent_location_id": None},
    ]))
    target_scope = AgentScope(target.user_id, False, frozenset({"CNEDOGE_RESIDENCIA"}),
                              frozenset({"RESIDENCIA_RENOVACION"}))
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())), \
         patch.object(agent_scope, "resolve_agent_scope_by_user_id", AsyncMock(return_value=target_scope)), \
         patch.object(rt, "resolve_agent", AsyncMock(return_value=target)), \
         patch.object(rt, "assign", assign):
        with pytest.raises(TranslatedException) as exc:
            await sr_routes.assign_escalation(queue_id=uuid4(), agent_id=target.profile_id,
                                              current_user=_user(), db=db, _=None)
    assert exc.value.status_code == 409 and exc.value.error_code is ErrorCode.TARGET_AGENT_OUT_OF_SCOPE
    assign.assert_not_awaited()


async def test_bulk_assign_skips_requests_the_target_cannot_open():
    ok_id, foreign_id = uuid4(), uuid4()
    target = rt.AgentRef(profile_id=uuid4(), user_id=uuid4(), name="Bea")
    db = SimpleNamespace(fetch=AsyncMock(return_value=[{"id": ok_id, "reference": "A", "status": "SUBMITTED"},
                                                       {"id": foreign_id, "reference": "B", "status": "SUBMITTED"}]))
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())), \
         patch.object(sr_routes, "_assignable_target", AsyncMock(return_value=target)), \
         patch.object(sr_routes, "_actor_agent", AsyncMock(return_value=None)), \
         patch.object(sr_routes, "target_handles_request",
                      AsyncMock(side_effect=lambda db, t, rid: rid == ok_id)), \
         patch.object(rt, "assign", AsyncMock()) as assign:
        out = await sr_routes.bulk_escalation_action(
            body=sr_routes.BulkEscalationAction(request_ids=[ok_id, foreign_id], action="assign",
                                                agent_id=target.profile_id),
            background_tasks=BackgroundTasks(), current_user=_user(), db=db, _=None)
    assert out["processed"] == 1 and out["failed"] == [str(foreign_id)]
    assert assign.await_args.args[1] == ok_id


async def test_bulk_action_filters_by_scope_in_sql_and_needs_a_supervisor():
    db = SimpleNamespace(fetch=AsyncMock(return_value=[]))
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())):
        with pytest.raises(HTTPException) as exc:
            await sr_routes.bulk_escalation_action(
                body=sr_routes.BulkEscalationAction(request_ids=[uuid4()], action="reject",
                                                    rejection_reason="forged papers"),
                background_tasks=BackgroundTasks(), current_user=_user(), db=db, _=None)
    assert exc.value.status_code == 404
    sql, *params = db.fetch.await_args.args
    assert "sr.entity_code = ANY($2::text[]) OR sr.workflow_code = ANY($3::text[])" in sql
    assert params[1:] == [["CNEDOGE"], ["PASAPORTE_NUEVO"]]
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup(supervisor=False))):
        with pytest.raises(TranslatedException):
            await sr_routes.bulk_escalation_action(
                body=sr_routes.BulkEscalationAction(request_ids=[uuid4()], action="reject",
                                                    rejection_reason="forged papers"),
                background_tasks=BackgroundTasks(), current_user=_user(), db=db, _=None)


async def test_escalation_badge_is_zero_for_non_supervisors_without_a_query():
    db = SimpleNamespace(fetchval=AsyncMock(return_value=7))
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup(supervisor=False))):
        assert await sr_routes.get_escalation_count(current_user=_user(), db=db, _=None) == {"count": 0}
    db.fetchval.assert_not_awaited()
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())):
        assert await sr_routes.get_escalation_count(current_user=_user(), db=db, _=None) == {"count": 7}
    assert "sr.entity_code = ANY($1::text[])" in db.fetchval.await_args.args[0]


async def test_escalation_list_flags_the_callers_own_escalations():
    me = _user()
    row = dict(id=uuid4(), reference="SR-9", workflow_code="PASAPORTE_NUEVO", status="UNDER_REVIEW",
               priority="NORMAL", escalation_reason="unclear photo", escalated_at=None, escalated_by=me.id,
               assigned_to=None, created_at=__import__("datetime").datetime(2026, 12, 1),
               esc_first="Me", esc_last="", esc_email="", asgn_first=None, asgn_last=None,
               escalation_status="pending", entity_location_id=None, location_name=None,
               sla_state="ok", age_hours=1.0, total_count=2)
    other = dict(row, id=uuid4(), escalated_by=str(uuid4()))
    db = SimpleNamespace(fetch=AsyncMock(return_value=[row, other]))
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())):
        out = await sr_routes.list_escalations(status_filter=None, include_resolved=False, page=1,
                                               page_size=50, workflow_code=None, location_id=None,
                                               escalated_by=None, priority=None, min_age_hours=None,
                                               sla_state=None, search=None, current_user=me, db=db, _=None)
    assert [i.escalated_by_me for i in out.items] == [True, False] and out.total == 2
    assert "sr.workflow_code = ANY(" in db.fetch.await_args.args[0]


# ─── dead letters ───────────────────────────────────────────────────────────

async def test_dead_letter_retry_checks_the_outbox_row():
    db = SimpleNamespace(fetchrow=AsyncMock(return_value={"entity_code": "DGT", "workflow_code": "CONDUCIR_NUEVO"}),
                         execute=AsyncMock(return_value="UPDATE 1"))
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())):
        with pytest.raises(HTTPException) as exc:
            await sr_routes.retry_dead_letter(item_id=uuid4(), current_user=_user(), db=db, _=None)
    assert exc.value.status_code == 404
    assert "FROM assignment_outbox" in db.fetchrow.await_args.args[0]
    db.execute.assert_not_awaited()

    db.fetchrow = AsyncMock(return_value={"entity_code": "CNEDOGE", "workflow_code": "PASAPORTE_NUEVO",
                                          "entity_location_id": None})
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())):
        out = await sr_routes.retry_dead_letter(item_id=uuid4(), current_user=_user(), db=db, _=None)
    assert out["message"].startswith("Item reset")


async def test_dead_letter_list_is_scoped():
    db = SimpleNamespace(fetch=AsyncMock(return_value=[]))
    with patch.object(sr_routes, "resolve_supervision", AsyncMock(return_value=_sup())):
        perms = SimpleNamespace(has_permission=AsyncMock(return_value=False))
        out = await sr_routes.get_dead_letters(current_user=_user(), db=db, _=None, permission_service=perms)
    sql, *params = db.fetch.await_args.args
    assert "ao.entity_code = ANY($1::text[]) OR ao.workflow_code = ANY($2::text[])" in sql
    assert params == [["CNEDOGE"], ["PASAPORTE_NUEVO"], sr_routes.DEAD_LETTER_LIMIT]
    assert out.total == 0 and not out.can_retry and not out.can_rebalance


# ─── static guards ──────────────────────────────────────────────────────────

def _route(name: str) -> ast.AsyncFunctionDef:
    tree = ast.parse(ROUTES.read_text(encoding="utf-8"))
    return next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def test_bulk_reassign_needs_the_write_permission():
    src = ast.unparse(_route("bulk_reassign").args)
    assert "permission_required('agent.manage_workload')" in src
    assert "agent.view_workload" not in src


def test_old_entity_equality_helpers_are_gone():
    """Exact entity_id equality refused child entities and let a caller
    without entity_id see every entity: no route may use it again."""
    text = ROUTES.read_text(encoding="utf-8")
    for name in ("_verify_entity_ownership", "_get_supervisor_workflow_scope"):
        assert name not in text, name


SCOPED_ROUTES = [
    "get_dashboard", "get_escalation_count", "list_agents", "get_agent_stats", "get_agent_forecast",
    "get_workload_balance", "list_escalations", "get_escalation_stats", "assign_escalation",
    "resolve_escalation", "supervisor_approve", "supervisor_reject", "bulk_escalation_action",
    "rebalance_workload", "get_agent_trends", "get_agent_assignments", "bulk_reassign",
    "reassign_request", "export_assignments", "get_proficiency_overview", "get_skills_gap",
    "get_dead_letters", "retry_dead_letter",
]


@pytest.mark.parametrize("name", SCOPED_ROUTES)
def test_supervisor_routes_resolve_the_scope(name):
    src = ast.unparse(_route(name))
    assert "resolve_supervision(" in src, name
    assert "get_agent_context(" not in src, name
