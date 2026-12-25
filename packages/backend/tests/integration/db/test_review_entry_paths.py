# -*- coding: utf-8 -*-
"""Entry into review, batches and appointments (phase 8, P8-2b).

Same committed-data world as test_request_transitions (review_world). Each
test fails on the code before P8-2b:

* a free request (payment_status 'not_required', free batches) was dropped
  by the outbox processor, so it never reached an agent;
* POST /submit let a paid DRAFT enter review unpaid, then approval +
  appointment completed it without payment;
* the health check only retried PAID requests, through an enqueue that is a
  no-op once the outbox row is 'completed' (no agent free at dispatch time);
* the batch bulk decision wrote columns that do not exist: every item failed;
* completing an appointment closed a request still under review (no
  decision, queue row and assignment left open).
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks

BACKEND_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(BACKEND_ROOT))

from app.modules.service_requests.services import request_transitions as rt  # noqa: E402
from tests.integration.db.review_world import (  # noqa: E402
    ENTITY, WORKFLOW, _race, _run, _state,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

FREE_WORKFLOW = "FP_VERIFICACION_FUNCIONARIO"  # predefined, EXPEDICION at 0
NO_APPOINTMENT_WORKFLOW = "CONTRATO_OBRA"   # workflows.requires_appointment = false
BATCH_WORKFLOW = "RESIDENCIA_PRIMERA_VEZ"   # in entities.workflow_codes of CNEDOGE


async def _unassign(w, *, status: str, payment_status, sr=None) -> None:
    """The world's request (or another) without agent, queue row or assignment."""
    sr = sr or w.sr

    async def go(c):
        async with c.transaction():
            await c.execute("DELETE FROM assignments WHERE item_id = $1", sr)
            await c.execute("DELETE FROM agent_work_queue WHERE item_id = $1", sr)
            await c.execute(
                "UPDATE service_requests SET status = $2::service_request_status_enum, payment_status = $3, "
                "assigned_to = NULL, assigned_at = NULL WHERE id = $1",
                sr, status, payment_status,
            )
    await _run(w, go)


async def _make_free(w, *, solicitud="expedicion") -> None:
    """The world's request becomes a free one (verification of a civil servant)."""
    await _run(w, lambda c: c.execute(
        "UPDATE service_requests SET workflow_code = $2, solicitud_type = $3 WHERE id = $1",
        w.sr, FREE_WORKFLOW, solicitud))


async def _extra_request(w, *, status="SUBMITTED", assigned_to=None, workflow=NO_APPOINTMENT_WORKFLOW,
                         batch=None, created_ago="0 minutes"):
    sr = uuid4()
    w.extra_srs.append(sr)

    async def go(c):
        await c.execute(
            f"""INSERT INTO service_requests (id, user_id, workflow_code, entity_code, status, payment_status,
                                              assigned_to, assigned_at, batch_id, created_at)
                VALUES ($1, $2, $3, $4, $5::service_request_status_enum, 'completed', $6,
                        CASE WHEN $6::uuid IS NULL THEN NULL ELSE NOW() END, $7,
                        NOW() - INTERVAL '{created_ago}')""",
            sr, w.citizen, workflow, ENTITY, status, assigned_to, batch,
        )
        if assigned_to:
            profile = w.p1 if assigned_to == w.u1 else w.p2
            await c.execute(
                """INSERT INTO agent_work_queue (item_type, item_id, entity_code, declaration_type, priority_score,
                                                 sla_deadline, status, assigned_to, assigned_at)
                   VALUES ('service_request', $1, $2, $3, 0, NOW() + INTERVAL '2 days', 'assigned', $4, NOW())""",
                sr, ENTITY, workflow, assigned_to,
            )
            await c.execute(
                """INSERT INTO assignments (item_id, item_type, agent_profile_id, assignment_method, status)
                   VALUES ($1, 'service_request', $2, 'auto', 'assigned')""",
                sr, profile,
            )
    await _run(w, go)
    return sr


async def _outbox_item(w, sr):
    row = await _run(w, lambda c: c.fetchrow(
        "SELECT id, event_type, service_request_id, entity_code FROM assignment_outbox "
        "WHERE service_request_id = $1 AND status = 'pending'", sr))
    assert row, "no pending outbox row"
    return dict(row)


def _pick(monkeypatch, profile_id, seen=None):
    from app.modules.assignment.services.auto_assignment_service import AutoAssignmentService

    async def fake_select(self, db, **kwargs):
        if seen is not None:
            seen.update(kwargs)
        return profile_id
    monkeypatch.setattr(AutoAssignmentService, "select_agent", fake_select)


# ─── entry into review ───────────────────────────────────────────────────────

async def test_free_draft_enters_review_and_the_outbox_assigns_it(world, monkeypatch):
    from app.modules.service_requests.services.assignment_outbox_service import assignment_outbox_service

    await _unassign(world, status="DRAFT", payment_status=None)
    await _make_free(world)
    result = await _run(world, lambda c: rt.submit_for_review(c, world.sr, citizen_user_id=world.citizen))
    assert (result.previous_status, result.new_status) == ("DRAFT", "SUBMITTED")
    s = await _state(world)
    assert (s["sr"]["status"], s["sr"]["payment_status"]) == ("SUBMITTED", "not_required")
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("pending", None)
    assert [(o["status"], o["event_type"]) for o in s["outbox"]] == [("pending", "SUBMITTED")]
    assert s["history"] == ["submitted"]

    _pick(monkeypatch, world.p2)
    item = await _outbox_item(world, world.sr)
    await _run(world, lambda c: assignment_outbox_service._process_single_item(c, item))
    s = await _state(world)
    assert s["sr"]["assigned_to"] == world.u2
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("assigned", world.u2)
    assert [(a["agent_profile_id"], a["status"]) for a in s["assignments"]] == [(world.p2, "assigned")]


async def test_outbox_dispatches_a_free_batch_request(world, monkeypatch):
    """batch_persist_service sets free batch requests SUBMITTED / not_required
    and enqueues them: the processor used to drop them (payment not completed)."""
    from app.modules.service_requests.services.assignment_outbox_service import assignment_outbox_service

    await _unassign(world, status="SUBMITTED", payment_status="not_required")
    await _run(world, lambda c: c.execute(
        """INSERT INTO assignment_outbox (service_request_id, workflow_code, entity_code, status)
           VALUES ($1, 'PASAPORTE_NUEVO', $2, 'pending')""", world.sr, ENTITY))
    _pick(monkeypatch, world.p2)
    item = await _outbox_item(world, world.sr)
    await _run(world, lambda c: assignment_outbox_service._process_single_item(c, item))
    s = await _state(world)
    assert s["sr"]["assigned_to"] == world.u2
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("assigned", world.u2)


async def test_a_paid_draft_cannot_enter_review_without_paying(world):
    await _unassign(world, status="DRAFT", payment_status=None)
    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.submit_for_review(
            c, world.sr, citizen_user_id=world.citizen))
    assert (exc.value.code, exc.value.http_status) == ("payment_required", 402)
    s = await _state(world)
    assert s["sr"]["status"] == "DRAFT" and s["queue"] is None and s["outbox"] == []


@pytest.mark.parametrize("workflow, solicitud, free", [
    (FREE_WORKFLOW, "expedicion", True),        # predefined, EXPEDICION explicitly 0
    (FREE_WORKFLOW, "renovacion", False),       # not configured: get_amount would price it 0
    (WORKFLOW, "expedicion", False),            # predefined, paid
    ("BUNDLE_PAYMENT", "expedicion", True),     # DB-only code: FIXED row at 0
    ("CONTRATO_OBRA", "expedicion", False),     # PERCENTAGE row at 0: priced from the contract
    ("P82_NO_SUCH_WORKFLOW", "expedicion", False),
])
async def test_free_means_a_tariff_explicitly_configured_at_zero(world, workflow, solicitud, free):
    from app.modules.service_requests.services.free_of_charge import is_free_of_charge

    assert await _run(world, lambda c: is_free_of_charge(c, workflow, solicitud)) is free


async def test_the_free_check_reads_the_locked_row(world):
    """The tariff inputs are read under the row lock: a draft switched to a
    paid solicitud type cannot slip through on an earlier free price."""
    await _unassign(world, status="DRAFT", payment_status=None)
    await _make_free(world, solicitud="renovacion")
    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.submit_for_review(c, world.sr, citizen_user_id=world.citizen))
    assert exc.value.code == "payment_required"


async def test_only_the_owner_can_submit(world):
    await _unassign(world, status="DRAFT", payment_status=None)
    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.submit_for_review(
            c, world.sr, citizen_user_id=world.u1))
    assert (exc.value.code, exc.value.http_status) == ("forbidden", 403)


async def test_resubmitted_documents_go_back_to_the_agent_who_asked(world):
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                          decision="request_documents", as_supervisor=False))
    await _run(world, lambda c: rt.submit_for_review(c, world.sr, citizen_user_id=world.citizen))
    s = await _state(world)
    assert s["sr"]["status"] == "SUBMITTED"
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("assigned", world.u1)
    assert [(a["agent_profile_id"], a["status"]) for a in s["assignments"]] == [(world.p1, "assigned")]
    assert s["outbox"] == []
    assert s["history"][-1] == "documents_resubmitted"
    # the agent can decide it again
    result = await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                                   decision="approve", as_supervisor=False))
    assert result.previous_status == "SUBMITTED"


async def test_resubmission_whose_holder_left_is_dispatched(world):
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                          decision="request_documents", as_supervisor=False))
    await _run(world, lambda c: c.execute("UPDATE agent_profiles SET is_active = false WHERE id = $1", world.p1))
    await _run(world, lambda c: rt.submit_for_review(c, world.sr, citizen_user_id=world.citizen))
    s = await _state(world)
    assert (s["sr"]["status"], s["sr"]["assigned_to"]) == ("SUBMITTED", None)
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("pending", None)
    assert [a["status"] for a in s["assignments"]] == ["cancelled"]
    assert [(o["status"], o["event_type"]) for o in s["outbox"]] == [("pending", "SUBMITTED")]


async def test_concurrent_resubmissions_have_a_single_winner(world):
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                          decision="request_documents", as_supervisor=False))
    results = await _race(
        world,
        lambda c: rt.submit_for_review(c, world.sr, citizen_user_id=world.citizen),
        lambda c: rt.submit_for_review(c, world.sr, citizen_user_id=world.citizen),
    )
    assert sorted(type(r).__name__ for r in results) == ["DecisionResult", "TransitionError"], results
    assert [r for r in results if isinstance(r, rt.TransitionError)][0].code == "status_changed"
    assert (await _state(world))["history"].count("documents_resubmitted") == 1


# ─── settled = paid or free ──────────────────────────────────────────────────

async def test_approving_a_free_request_completes_it_without_a_payment(world):
    await _run(world, lambda c: c.execute(
        "UPDATE service_requests SET workflow_code = $2, payment_status = 'not_required' WHERE id = $1",
        world.sr, NO_APPOINTMENT_WORKFLOW))
    result = await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                                   decision="approve", as_supervisor=False))
    assert result.new_status == "COMPLETED"


async def test_approving_an_unpaid_request_does_not_complete_it(world):
    await _run(world, lambda c: c.execute(
        "UPDATE service_requests SET workflow_code = $2, payment_status = 'pending' WHERE id = $1",
        world.sr, NO_APPOINTMENT_WORKFLOW))
    result = await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                                   decision="approve", as_supervisor=False))
    assert result.new_status == "DOSSIER_VALIDE"


# ─── health check ────────────────────────────────────────────────────────────

async def test_health_check_dispatches_review_requests_nobody_took(world):
    """No agent was free when the outbox processed them: their row is
    'completed' and they wait unassigned. Retried once per threshold, never
    while escalated or in flight."""
    from app.modules.service_requests.services.assignment_outbox_service import assignment_outbox_service

    threshold = assignment_outbox_service.ORPHAN_THRESHOLD_MINUTES
    old = f"{threshold * 3} minutes"
    stale = await _extra_request(world, created_ago=old)          # completed long ago -> retried
    recent = await _extra_request(world, created_ago=old)         # completed just now -> throttled
    escalated = await _extra_request(world, created_ago=old)      # supervisor queue -> skipped

    c = await world.connect()
    try:
        tr = c.transaction()
        await tr.start()
        try:
            await c.execute(
                "UPDATE service_requests SET escalated = true, escalated_at = NOW(), escalated_by = $2, "
                "escalation_reason = 'complex file' WHERE id = $1", escalated, world.u1)
            for sr, age in ((stale, old), (recent, "0 minutes"), (escalated, old)):
                await c.execute(
                    f"""INSERT INTO assignment_outbox (service_request_id, workflow_code, entity_code, status,
                                                       processed_at, updated_at)
                        VALUES ($1, $2, $3, 'completed', NOW() - INTERVAL '{age}', NOW() - INTERVAL '{age}')""",
                    sr, NO_APPOINTMENT_WORKFLOW, ENTITY)
            results = await assignment_outbox_service.run_health_check(c)
            rows = {r["service_request_id"]: (r["status"], r["event_type"]) for r in await c.fetch(
                "SELECT service_request_id, status, event_type FROM assignment_outbox "
                "WHERE service_request_id = ANY($1::uuid[])", [stale, recent, escalated])}
        finally:
            await tr.rollback()
    finally:
        await c.close()
    assert rows[stale] == ("pending", "REDISPATCH")
    assert rows[recent] == ("completed", "PAYMENT_COMPLETED")
    assert rows[escalated] == ("completed", "PAYMENT_COMPLETED")
    assert results["orphans_requeued"] >= 1


# ─── appointments ────────────────────────────────────────────────────────────

async def _reservation(w, sr=None):
    return await _run(w, lambda c: c.fetchval(
        """INSERT INTO appointment_reservations (service_request_id, appointment_date, appointment_time)
           VALUES ($1, CURRENT_DATE, '09:00') RETURNING id""", sr or w.sr))


async def _reservation_status(w, rid):
    return await _run(w, lambda c: c.fetchval("SELECT status FROM appointment_reservations WHERE id = $1", rid))


async def test_an_appointment_cannot_close_a_request_under_review(world):
    rid = await _reservation(world)
    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.complete_appointment(c, rid, actor_user_id=world.u1))
    assert exc.value.code == "decision_pending"
    assert await _reservation_status(world, rid) == "scheduled"
    s = await _state(world)
    assert s["sr"]["status"] == "SUBMITTED" and s["queue"]["status"] == "assigned"


async def test_an_appointment_cannot_close_an_unpaid_approved_request(world):
    await _run(world, lambda c: c.execute(
        "UPDATE service_requests SET status = 'DOSSIER_VALIDE', payment_status = 'pending' WHERE id = $1", world.sr))
    rid = await _reservation(world)
    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.complete_appointment(c, rid, actor_user_id=world.u1))
    assert exc.value.code == "payment_pending"
    assert await _reservation_status(world, rid) == "scheduled"


async def test_an_appointment_closes_an_approved_paid_request(world):
    await _run(world, lambda c: c.execute(
        "UPDATE service_requests SET status = 'CITA_SCHEDULED' WHERE id = $1", world.sr))
    rid = await _reservation(world)
    result = await _run(world, lambda c: rt.complete_appointment(c, rid, actor_user_id=world.u1, notes="seen"))
    assert (result["previous_status"], result["new_status"]) == ("CITA_SCHEDULED", "COMPLETED")
    assert await _reservation_status(world, rid) == "completed"
    s = await _state(world)
    assert s["sr"]["status"] == "COMPLETED" and s["history"][-1] == "appointment_completed"
    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.complete_appointment(c, rid, actor_user_id=world.u1))
    assert exc.value.code == "already_completed"


async def test_an_appointment_of_a_closed_request_only_records_attendance(world):
    await _run(world, lambda c: c.execute(
        "UPDATE service_requests SET status = 'REJECTED' WHERE id = $1", world.sr))
    rid = await _reservation(world)
    result = await _run(world, lambda c: rt.complete_appointment(c, rid, actor_user_id=world.u1))
    assert result["new_status"] == "REJECTED"
    assert await _reservation_status(world, rid) == "completed"


# ─── batches ─────────────────────────────────────────────────────────────────

async def _batch(w, items):
    """A batch whose items are the given requests (in order)."""
    w.batch = uuid4()

    async def go(c):
        await c.execute(
            """INSERT INTO batch_requests (id, submitted_by, workflow_code, status, reference)
               VALUES ($1, $2, $3, 'PAID', $4)""",
            w.batch, w.citizen, BATCH_WORKFLOW, f"P82-{w.tag}")
        for order, sr in enumerate(items):
            await c.execute("UPDATE service_requests SET batch_id = $2 WHERE id = $1", sr, w.batch)
            await c.execute(
                """INSERT INTO batch_request_items (batch_id, beneficiary_name, service_request_id, item_order)
                   VALUES ($1, $2, $3, $4)""",
                w.batch, f"Beneficiary {order}", sr, order)
    await _run(w, go)


async def test_auto_assign_keeps_a_batch_with_the_agent_handling_it(world):
    """p1 already holds the batch's first request (load 1, others 0): plain
    scoring would pick a less loaded agent; batch affinity picks p1."""
    second = await _extra_request(world, workflow="PASAPORTE_NUEVO")
    await _batch(world, [world.sr, second])
    agent = await _run(world, lambda c: rt.auto_assign(c, second))
    assert agent is not None and agent.profile_id == world.p1
    s = await _state(world, second)
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("assigned", world.u1)


async def test_batch_affinity_never_overrides_an_exclusion(world, monkeypatch):
    second = await _extra_request(world, workflow="PASAPORTE_NUEVO", assigned_to=world.u1)
    await _batch(world, [world.sr, second])
    await _run(world, lambda c: rt.release(c, second, agent_user_id=world.u1))
    seen = {}
    _pick(monkeypatch, world.p2, seen)
    await _run(world, lambda c: rt.auto_assign(c, second))
    assert seen["preferred_profile_ids"] == [world.p1]
    assert seen["exclude_profile_ids"] == [world.p1]
    from app.modules.assignment.services.auto_assignment_service import AutoAssignmentService
    monkeypatch.undo()
    picked = await _run(world, lambda c: AutoAssignmentService().select_agent(
        c, item_id=second, item_type="service_request",
        item_data={"workflow_code": "PASAPORTE_NUEVO", "entity_code": ENTITY}, entity_type="entity",
        entity_code=ENTITY, exclude_profile_ids=[world.p1], preferred_profile_ids=[world.p1]))
    assert picked != world.p1


async def test_batch_bulk_decision_decides_the_requests_the_agent_holds(world):
    from app.modules.batch_requests.api.batch_routes import agent_bulk_decision
    from app.modules.batch_requests.models.batch_request import BulkDecisionRequest

    await _run(world, lambda c: c.execute(
        "UPDATE service_requests SET workflow_code = $2 WHERE id = $1", world.sr, NO_APPOINTMENT_WORKFLOW))
    mine = await _extra_request(world, assigned_to=world.u1)
    theirs = await _extra_request(world, assigned_to=world.u2)
    await _batch(world, [world.sr, mine, theirs])

    actor = SimpleNamespace(id=world.u1, first_name="AgentOne", last_name="P82")
    scope = SimpleNamespace(require_entity=lambda code: None)
    tasks = BackgroundTasks()
    c = await world.connect()
    try:
        response = await agent_bulk_decision(
            background_tasks=tasks, entity_code=ENTITY, batch_id=world.batch,
            body=BulkDecisionRequest(decision="approve", comments="lot ok"),
            db=c, scope=scope, current_user=actor, _=None)
    finally:
        await c.close()

    assert (response.processed, response.failed, response.batch_completed) == (2, 1, False)
    assert [e["code"] for e in response.errors] == ["not_assigned"]
    for sr in (world.sr, mine):
        s = await _state(world, sr)
        assert s["sr"]["status"] == "COMPLETED"
        assert s["queue"]["status"] == "completed"
        assert [a["status"] for a in s["assignments"]] == ["completed"]
    s = await _state(world, theirs)
    assert s["sr"]["status"] == "SUBMITTED" and s["queue"]["assigned_to"] == world.u2
    assert len(tasks.tasks) == 2, "one approval effect (PDF + notification) per decided request"
    details = await _run(world, lambda c: c.fetchval(
        "SELECT details FROM service_request_history WHERE service_request_id = $1 AND action = 'status_change'",
        mine))
    assert '"bulk": true' in details and str(world.batch) in details
