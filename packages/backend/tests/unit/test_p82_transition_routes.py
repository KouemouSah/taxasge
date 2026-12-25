"""Routes of the review lifecycle delegate to request_transitions (P8-2).

The database behaviour is covered by tests/integration/db/test_request_transitions.py;
here the route functions are called directly with the transition service
mocked, to pin what each route hands over and how refusals surface:
  * a TransitionError keeps its HTTP status (403 not holder, 409 conflict);
  * the supervisor approve/reject run the same post-commit effects as an
    agent decision (certificate PDF + notification), instead of a bare event;
  * the bulk action processes each request in its own transition and reports
    the ones refused instead of failing the whole batch;
  * escalation forwards the agent's priority_boost.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException

from app.modules.assignment.api import supervisor_routes
from app.modules.service_requests.api import agent_routes
from app.modules.service_requests.services import request_transitions as rt

pytestmark = pytest.mark.asyncio


def _user(role="agent"):
    return SimpleNamespace(id=str(uuid4()), role=role, email="agent@test.invalid",
                           first_name="Ana", last_name="Agent")


def _locked(**over):
    base = dict(id=uuid4(), reference="SR-1", status="SUBMITTED", workflow_code="PASAPORTE_NUEVO",
                entity_code="CNEDOGE", entity_location_id=None, user_id=uuid4(), assigned_to=None,
                escalated=False, escalated_by=None, batch_id=None, cita_date=None, form_data={})
    base.update(over)
    return rt.LockedRequest(**base)


def _scope():
    return SimpleNamespace(require_request=AsyncMock())


def _supervision():
    """A CNEDOGE supervisor (scope of app/core/agent_scope)."""
    from app.core.agent_scope import AgentScope
    scope = AgentScope(uuid4(), False, frozenset({"CNEDOGE"}), frozenset({"PASAPORTE_NUEVO"}))
    return supervisor_routes.Supervision(scope, {"is_supervisor": True}, [uuid4()])


# ─── agent decision ──────────────────────────────────────────────────────────

async def test_decision_refusal_keeps_its_http_status():
    decide = AsyncMock(side_effect=rt.TransitionError("not_assigned", "This request is not assigned to you", 403))
    with patch.object(rt, "decide", decide):
        with pytest.raises(HTTPException) as exc:
            await agent_routes.make_decision(
                request_id=uuid4(), decision=agent_routes.AgentDecision(decision="approve"),
                background_tasks=BackgroundTasks(), db=MagicMock(), scope=_scope(),
                current_user=_user(), _=None)
    assert exc.value.status_code == 403


async def test_reject_requires_a_reason_before_touching_the_request():
    decide = AsyncMock()
    with patch.object(rt, "decide", decide):
        with pytest.raises(HTTPException) as exc:
            await agent_routes.make_decision(
                request_id=uuid4(), decision=agent_routes.AgentDecision(decision="reject"),
                background_tasks=BackgroundTasks(), db=MagicMock(), scope=_scope(),
                current_user=_user(), _=None)
    assert exc.value.status_code == 400
    decide.assert_not_awaited()


async def test_reject_schedules_the_citizen_notification():
    sr = _locked()
    decide = AsyncMock(return_value=rt.DecisionResult(sr, "SUBMITTED", "REJECTED"))
    tasks = BackgroundTasks()
    with patch.object(rt, "decide", decide):
        out = await agent_routes.make_decision(
            request_id=sr.id,
            decision=agent_routes.AgentDecision(decision="reject", rejection_reason="photo missing"),
            background_tasks=tasks, db=MagicMock(), scope=_scope(), current_user=_user(), _=None)
    assert out["new_status"] == "REJECTED"
    kwargs = decide.await_args.kwargs
    assert kwargs["as_supervisor"] is False and kwargs["rejection_reason"] == "photo missing"
    assert [t.func.__name__ for t in tasks.tasks] == ["_bg_reject_notify"]


def test_known_refusals_use_the_translated_errors():
    err = rt.http_error(rt.TransitionError("status_changed", "Request is 'REJECTED'"))
    assert (err.status_code, err.detail) == (409, "El estado fue modificado por otro agente")
    err = rt.http_error(rt.TransitionError("not_assigned", "x", 403))
    assert (err.status_code, err.detail) == (403, "La solicitud no está asignada a usted")
    err = rt.http_error(rt.TransitionError("escalator_unavailable", "The agent who escalated is gone"))
    assert (err.status_code, err.detail) == (409, "The agent who escalated is gone")


# ─── escalation / release ────────────────────────────────────────────────────

async def test_escalation_forwards_the_priority_boost():
    escalate = AsyncMock(return_value=_locked(reference="SR-9"))
    with patch.object(rt, "escalate", escalate):
        out = await agent_routes.escalate_request(
            request_id=uuid4(),
            escalation=agent_routes.EscalationRequest(reason="document looks forged", priority_boost=30),
            db=MagicMock(), scope=_scope(), current_user=_user(), _=None)
    assert out["reference"] == "SR-9"
    assert escalate.await_args.kwargs["priority_boost"] == 30


async def test_release_of_a_foreign_queue_item_is_404():
    db = SimpleNamespace(fetchval=AsyncMock(return_value=None))
    release = AsyncMock()
    with patch.object(rt, "release", release):
        with pytest.raises(HTTPException) as exc:
            await agent_routes.release_item(queue_id=str(uuid4()), reason=None, db=db,
                                            current_user=_user(), _=None)
    assert exc.value.status_code == 404
    release.assert_not_awaited()


async def test_release_after_a_decision_is_409():
    db = SimpleNamespace(fetchval=AsyncMock(return_value=uuid4()))
    release = AsyncMock(side_effect=rt.TransitionError("status_changed", "Request is 'DOSSIER_VALIDE'"))
    with patch.object(rt, "release", release):
        with pytest.raises(HTTPException) as exc:
            await agent_routes.release_item(queue_id=str(uuid4()), reason="busy", db=db,
                                            current_user=_user(), _=None)
    assert exc.value.status_code == 409


def test_agent_side_resolve_escalation_route_is_gone():
    paths = {r.path for r in agent_routes.router.routes}
    assert not any(p.endswith("/resolve-escalation") for p in paths)


# ─── supervisor ──────────────────────────────────────────────────────────────

async def test_supervisor_approve_runs_the_agent_decision_effects():
    sr = _locked(escalated=True)
    decide = AsyncMock(return_value=rt.DecisionResult(sr, "UNDER_REVIEW", "DOSSIER_VALIDE"))
    after = AsyncMock(return_value=("DOSSIER_VALIDE", None))
    tasks = BackgroundTasks()
    with patch.object(rt, "decide", decide), \
         patch.object(supervisor_routes.DecisionEffects, "after_approve", after):
        out = await supervisor_routes.supervisor_approve(
            queue_id=sr.id, request_data=supervisor_routes.SupervisorApproveRequest(notes="ok"),
            background_tasks=tasks, current_user=_user("admin"), db=MagicMock(), _=None)
    assert out["new_status"] == "DOSSIER_VALIDE"
    assert decide.await_args.kwargs["as_supervisor"] is True
    assert [t.func.__name__ for t in tasks.tasks] == ["_bg_approve_pdf_and_notify"]


async def test_supervisor_reject_of_a_non_escalated_request_is_409():
    decide = AsyncMock(side_effect=rt.TransitionError("not_escalated", "Service request is not escalated"))
    with patch.object(rt, "decide", decide):
        with pytest.raises(HTTPException) as exc:
            await supervisor_routes.supervisor_reject(
                queue_id=uuid4(),
                request_data=supervisor_routes.SupervisorRejectRequest(rejection_reason="forged papers"),
                background_tasks=BackgroundTasks(), current_user=_user("admin"), db=MagicMock(), _=None)
    assert exc.value.status_code == 409


async def test_bulk_action_reports_refused_requests_and_keeps_going():
    ok_id, refused_id, out_of_scope = uuid4(), uuid4(), uuid4()
    db = SimpleNamespace(
        fetch=AsyncMock(return_value=[{"id": ok_id, "reference": "A", "status": "SUBMITTED"},
                                      {"id": refused_id, "reference": "B", "status": "SUBMITTED"}]),
    )

    async def resolve(conn, rid, **kw):
        if rid == refused_id:
            raise rt.TransitionError("escalator_unavailable", "agent inactive")
        return SimpleNamespace(user_id=uuid4())

    with patch.object(rt, "return_to_escalator", AsyncMock(side_effect=resolve)) as back, \
         patch.object(rt, "agent_for_user", AsyncMock(return_value=None)), \
         patch.object(supervisor_routes, "resolve_supervision", AsyncMock(return_value=_supervision())):
        out = await supervisor_routes.bulk_escalation_action(
            body=supervisor_routes.BulkEscalationAction(
                request_ids=[ok_id, refused_id, out_of_scope], action="resolve",
                resolution_notes="checked by supervisor"),
            background_tasks=BackgroundTasks(), current_user=_user("supervisor"), db=db, _=None)
    assert out["processed"] == 1
    assert set(out["failed"]) == {str(refused_id), str(out_of_scope)}
    assert back.await_count == 2


async def test_takeover_goes_through_the_transition_service():
    target = rt.AgentRef(profile_id=uuid4(), user_id=uuid4(), name="Bea")
    assignment_id = uuid4()
    db = SimpleNamespace(fetchrow=AsyncMock(return_value={"entity_code": "CNEDOGE", "entity_location_id": None}))
    with patch.object(rt, "resolve_agent", AsyncMock(return_value=target)), \
         patch.object(rt, "agent_for_user", AsyncMock(return_value=None)), \
         patch.object(supervisor_routes, "require_target_handles", AsyncMock()) as handles, \
         patch.object(rt, "assign", AsyncMock(return_value=assignment_id)) as assign:
        out = await supervisor_routes.reassign_request(
            request_id=uuid4(),
            body=supervisor_routes.ReassignRequestBody(target_agent_id=target.profile_id, reason="sick"),
            current_user=_user("admin"), db=db, _=None)
    assert handles.await_args.args[1] is target
    assert out == {"success": True, "assignment_id": str(assignment_id), "target_agent_name": "Bea"}
    assert assign.await_args.kwargs["target"] is target
    assert assign.await_args.kwargs["escalated"] is False
