# -*- coding: utf-8 -*-
"""Review lifecycle of a service request (request_transitions, phase 8 P8-2).

Unlike the other files in this folder, these tests COMMIT their data: the
races they check need several connections to see the same rows. Every test
creates its own citizen, two CNEDOGE agents and one request with fresh ids
(``p82-…@fixture.invalid``) and deletes them afterwards, so they stay
independent of fixtures.sql and of each other.

Deterministic races: a third connection holds the request row lock while two
transitions start; both must queue on the lock. Without the ``FOR UPDATE`` +
status re-check under the lock, both would read SUBMITTED and both succeed.
"""

import asyncio
import sys
from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest
import pytest_asyncio

BACKEND_ROOT = Path(__file__).parent.parent.parent.parent
sys.path.insert(0, str(BACKEND_ROOT))

from app.modules.service_requests.services import request_transitions as rt  # noqa: E402
from tests.integration.db.conftest import _require_throwaway_url  # noqa: E402

pytestmark = [pytest.mark.asyncio, pytest.mark.requires_db]

WORKFLOW = "PASAPORTE_NUEVO"
ENTITY = "CNEDOGE"


class World:
    def __init__(self, url: str):
        self.url = url
        self.tag = uuid4().hex[:10]
        self.citizen = uuid4()
        self.u1, self.u2 = uuid4(), uuid4()
        self.p1: UUID = None
        self.p2: UUID = None
        self.sr = uuid4()

    async def connect(self) -> asyncpg.Connection:
        return await asyncpg.connect(self.url)


async def _setup(c: asyncpg.Connection, w: World) -> None:
    entity_id = await c.fetchval("SELECT id FROM entities WHERE code = $1", ENTITY)
    if not entity_id:
        pytest.fail(f"entity {ENTITY} missing from the seeded catalogue")
    role_id = await c.fetchval("SELECT id FROM roles WHERE code = 'citizen'")
    for uid, role, name in ((w.citizen, "citizen", "Citizen"), (w.u1, "agent", "AgentOne"),
                            (w.u2, "agent", "AgentTwo")):
        await c.execute(
            """INSERT INTO users (id, email, password_hash, first_name, last_name, role, role_id, status)
               VALUES ($1, $2, '!no-login', $3, 'P82', $4::user_role_enum, $5, 'active')""",
            uid, f"p82-{w.tag}-{name.lower()}@fixture.invalid", name, role, role_id,
        )
    profiles = []
    for uid in (w.u1, w.u2):
        pid = await c.fetchval(
            """INSERT INTO agent_profiles (user_id, agent_type, entity_id, is_active)
               VALUES ($1, 'entity_agent', $2, true) RETURNING id""",
            uid, entity_id,
        )
        await c.execute(
            "INSERT INTO agent_workloads (agent_profile_id, agent_id) VALUES ($1, $2)", pid, uid
        )
        profiles.append(pid)
    w.p1, w.p2 = profiles
    await c.execute(
        """INSERT INTO service_requests (id, user_id, workflow_code, entity_code, status,
                                         payment_status, assigned_to, assigned_at)
           VALUES ($1, $2, $3, $4, 'SUBMITTED', 'completed', $5, NOW())""",
        w.sr, w.citizen, WORKFLOW, ENTITY, w.u1,
    )
    await c.execute(
        """INSERT INTO agent_work_queue (item_type, item_id, entity_code, declaration_type,
                                         priority_score, sla_deadline, status, assigned_to, assigned_at)
           VALUES ('service_request', $1, $2, $3, 0, NOW() + INTERVAL '2 days', 'assigned', $4, NOW())""",
        w.sr, ENTITY, WORKFLOW, w.u1,
    )
    await c.execute(
        """INSERT INTO assignments (item_id, item_type, agent_profile_id, assignment_method, status)
           VALUES ($1, 'service_request', $2, 'auto', 'assigned')""",
        w.sr, w.p1,
    )


async def _cleanup(c: asyncpg.Connection, w: World) -> None:
    profiles = [p for p in (w.p1, w.p2) if p]
    await c.execute("DELETE FROM service_request_history WHERE service_request_id = $1", w.sr)
    await c.execute("DELETE FROM assignment_outbox WHERE service_request_id = $1", w.sr)
    await c.execute("DELETE FROM agent_work_queue WHERE item_type = 'service_request' AND item_id = $1", w.sr)
    await c.execute("DELETE FROM assignments WHERE item_id = $1", w.sr)
    await c.execute("DELETE FROM service_requests WHERE id = $1", w.sr)
    await c.execute("DELETE FROM agent_workflow_proficiency WHERE agent_profile_id = ANY($1::uuid[])", profiles)
    await c.execute("DELETE FROM agent_workloads WHERE agent_profile_id = ANY($1::uuid[])", profiles)
    await c.execute("DELETE FROM agent_profiles WHERE id = ANY($1::uuid[])", profiles)
    await c.execute("DELETE FROM users WHERE id = ANY($1::uuid[])", [w.citizen, w.u1, w.u2])


@pytest_asyncio.fixture(scope="function")
async def world():
    w = World(_require_throwaway_url())
    c = await w.connect()
    try:
        async with c.transaction():
            await _setup(c, w)
        yield w
    finally:
        await _cleanup(c, w)
        await c.close()


async def _state(w: World) -> dict:
    c = await w.connect()
    try:
        sr = await c.fetchrow(
            "SELECT status::text AS status, assigned_to, escalated, escalated_by FROM service_requests WHERE id = $1",
            w.sr,
        )
        q = await c.fetchrow(
            "SELECT status, assigned_to, escalated, priority_score FROM agent_work_queue "
            "WHERE item_type = 'service_request' AND item_id = $1",
            w.sr,
        )
        a = await c.fetch(
            "SELECT agent_profile_id, status::text AS status, reassigned_to_profile_id FROM assignments "
            "WHERE item_id = $1 ORDER BY created_at, assigned_at",
            w.sr,
        )
        loads = {r["agent_profile_id"]: r["current_assignments"] for r in await c.fetch(
            "SELECT agent_profile_id, current_assignments FROM agent_workloads "
            "WHERE agent_profile_id = ANY($1::uuid[])", [w.p1, w.p2])}
        history = [r["action"] for r in await c.fetch(
            "SELECT action FROM service_request_history WHERE service_request_id = $1 ORDER BY performed_at, id",
            w.sr)]
        outbox = await c.fetch(
            "SELECT status, event_type FROM assignment_outbox WHERE service_request_id = $1", w.sr
        )
        return {"sr": sr, "queue": q, "assignments": a, "loads": loads,
                "history": history, "outbox": outbox}
    finally:
        await c.close()


async def _race(w: World, *transitions):
    """Run the transitions on separate connections while a third one holds the
    request row lock, so all of them start before any can proceed."""
    holder = await w.connect()
    conns = [await w.connect() for _ in transitions]
    try:
        tr = holder.transaction()
        await tr.start()
        await holder.execute("SELECT 1 FROM service_requests WHERE id = $1 FOR UPDATE", w.sr)
        tasks = [asyncio.create_task(t(c)) for t, c in zip(transitions, conns)]
        await asyncio.sleep(0.5)
        assert not any(t.done() for t in tasks), "a transition did not wait for the row lock"
        await tr.rollback()
        return await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        for c in conns + [holder]:
            await c.close()


async def _run(w: World, fn):
    c = await w.connect()
    try:
        return await fn(c)
    finally:
        await c.close()


# ─── decisions ───────────────────────────────────────────────────────────────

async def test_concurrent_approve_and_reject_have_a_single_winner(world):
    results = await _race(
        world,
        lambda c: rt.decide(c, world.sr, actor_user_id=world.u1, decision="approve", as_supervisor=False),
        lambda c: rt.decide(c, world.sr, actor_user_id=world.u1, decision="reject",
                            as_supervisor=False, rejection_reason="incomplete file"),
    )
    winners = [r for r in results if isinstance(r, rt.DecisionResult)]
    losers = [r for r in results if isinstance(r, rt.TransitionError)]
    assert len(winners) == 1 and len(losers) == 1, results
    assert losers[0].code == "status_changed"

    s = await _state(world)
    assert s["sr"]["status"] == winners[0].new_status
    assert s["history"].count("status_change") == 1
    assert s["queue"]["status"] == "completed"
    assert [a["status"] for a in s["assignments"]] == ["completed"]
    assert s["loads"][world.p1] == 0


async def test_only_the_holder_can_decide(world):
    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u2,
                                              decision="approve", as_supervisor=False))
    assert exc.value.http_status == 403
    assert (await _state(world))["sr"]["status"] == "SUBMITTED"


async def test_request_documents_keeps_the_agent_then_reassign_while_waiting(world):
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                          decision="request_documents", as_supervisor=False,
                                          comment="passport copy unreadable"))
    s = await _state(world)
    assert s["sr"]["status"] == "DOCUMENTS_REQUIRED"
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("waiting_documents", world.u1)
    assert [a["status"] for a in s["assignments"]] == ["assigned"]

    target = await _run(world, lambda c: rt.resolve_agent(c, world.p2))
    await _run(world, lambda c: rt.assign(c, world.sr, target=target, actor_user_id=None))
    s = await _state(world)
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("waiting_documents", world.u2)
    assert s["sr"]["status"] == "DOCUMENTS_REQUIRED"


async def test_decision_records_completion_feedback(world):
    """The completion feedback used to overflow agent_workloads.success_rate
    (percentage written into a 0..1 ratio column) and be rolled back."""
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                          decision="approve", as_supervisor=False))
    c = await world.connect()
    try:
        prof = await c.fetchrow(
            "SELECT completions_total, success_rate FROM agent_workflow_proficiency "
            "WHERE agent_profile_id = $1 AND workflow_code = $2", world.p1, WORKFLOW)
        ratio = await c.fetchval(
            "SELECT success_rate FROM agent_workloads WHERE agent_profile_id = $1", world.p1)
    finally:
        await c.close()
    assert prof is not None and prof["completions_total"] == 1
    assert float(prof["success_rate"]) == 100.0
    assert float(ratio) == 1.0


# ─── reassignment ────────────────────────────────────────────────────────────

async def test_reassign_moves_the_right_to_decide(world):
    target = await _run(world, lambda c: rt.resolve_agent(c, world.p2))
    await _run(world, lambda c: rt.assign(c, world.sr, target=target, actor_user_id=None,
                                          comment="takeover"))
    s = await _state(world)
    assert s["sr"]["assigned_to"] == world.u2
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("assigned", world.u2)
    assert [(a["agent_profile_id"], a["status"]) for a in s["assignments"]] == [
        (world.p1, "reassigned"), (world.p2, "assigned")]
    assert s["assignments"][0]["reassigned_to_profile_id"] == world.p2
    assert s["loads"] == {world.p1: 0, world.p2: 1}

    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                              decision="approve", as_supervisor=False))
    assert exc.value.http_status == 403
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u2,
                                          decision="approve", as_supervisor=False))
    assert (await _state(world))["loads"] == {world.p1: 0, world.p2: 0}


async def test_reassign_racing_a_decision_never_both_succeed(world):
    target = await _run(world, lambda c: rt.resolve_agent(c, world.p2))
    results = await _race(
        world,
        lambda c: rt.decide(c, world.sr, actor_user_id=world.u1, decision="approve", as_supervisor=False),
        lambda c: rt.assign(c, world.sr, target=target, actor_user_id=None),
    )
    assert sum(not isinstance(r, Exception) for r in results) == 1, results
    s = await _state(world)
    open_rows = [a for a in s["assignments"] if a["status"] in rt.OPEN_ASSIGNMENT_STATUSES]
    if s["sr"]["status"] == "SUBMITTED":          # the reassignment won
        assert [a["agent_profile_id"] for a in open_rows] == [world.p2]
    else:                                         # the decision won
        assert open_rows == [] and s["queue"]["status"] == "completed"


# ─── release / escalation ────────────────────────────────────────────────────

async def test_release_after_a_decision_is_refused(world):
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                          decision="approve", as_supervisor=False))
    with pytest.raises(rt.TransitionError) as exc:
        await _run(world, lambda c: rt.release(c, world.sr, agent_user_id=world.u1))
    assert exc.value.code == "status_changed"
    assert (await _state(world))["sr"]["status"] != "SUBMITTED"


async def test_release_reopens_dispatch_and_excludes_the_agent(world):
    c = await world.connect()
    await c.execute(
        """INSERT INTO assignment_outbox (service_request_id, workflow_code, entity_code, status)
           VALUES ($1, $2, $3, 'completed')""", world.sr, WORKFLOW, ENTITY)
    await c.close()

    await _run(world, lambda c: rt.release(c, world.sr, agent_user_id=world.u1, reason="on leave"))
    s = await _state(world)
    assert s["sr"]["assigned_to"] is None and s["sr"]["status"] == "SUBMITTED"
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("pending", None)
    assert [a["status"] for a in s["assignments"]] == ["cancelled"]
    assert [(o["status"], o["event_type"]) for o in s["outbox"]] == [("pending", "REDISPATCH")]
    assert await _run(world, lambda c: rt.excluded_profiles(c, world.sr)) == [world.p1]
    assert s["loads"][world.p1] == 0


async def test_escalation_blocks_the_agent_and_the_supervisor_decides(world):
    base = (await _state(world))["queue"]["priority_score"]
    await _run(world, lambda c: rt.escalate(c, world.sr, agent_user_id=world.u1,
                                            reason="suspected forged document", priority_boost=10))
    s = await _state(world)
    assert s["sr"]["escalated"] and s["sr"]["assigned_to"] is None and s["sr"]["escalated_by"] == world.u1
    assert (s["queue"]["status"], s["queue"]["assigned_to"], s["queue"]["escalated"]) == ("escalated", None, True)
    assert s["queue"]["priority_score"] > base
    assert [a["status"] for a in s["assignments"]] == ["cancelled"]

    with pytest.raises(rt.TransitionError):
        await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                              decision="approve", as_supervisor=False))
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u2,
                                          decision="reject", as_supervisor=True,
                                          rejection_reason="forged document confirmed"))
    s = await _state(world)
    assert s["sr"]["status"] == "REJECTED" and not s["sr"]["escalated"]
    assert s["queue"]["status"] == "completed"
    assert "supervisor_reject" in s["history"]


async def test_resolving_an_escalation_returns_it_to_the_escalating_agent(world):
    await _run(world, lambda c: rt.escalate(c, world.sr, agent_user_id=world.u1,
                                            reason="needs a second opinion", priority_boost=0))
    target = await _run(world, lambda c: rt.return_to_escalator(
        c, world.sr, actor_user_id=world.u2, actor_profile_id=world.p2, notes="checked: genuine"))
    assert target.user_id == world.u1
    s = await _state(world)
    assert not s["sr"]["escalated"] and s["sr"]["assigned_to"] == world.u1
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("assigned", world.u1)
    await _run(world, lambda c: rt.decide(c, world.sr, actor_user_id=world.u1,
                                          decision="approve", as_supervisor=False))


async def test_expired_escalation_goes_back_to_dispatch(world):
    await _run(world, lambda c: rt.escalate(c, world.sr, agent_user_id=world.u1,
                                            reason="nobody answers", priority_boost=0))
    assert await _run(world, lambda c: rt.expire_escalation(c, world.sr, hours=72)) is not None
    s = await _state(world)
    assert not s["sr"]["escalated"] and s["sr"]["assigned_to"] is None
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("pending", None)
    assert [(o["status"], o["event_type"]) for o in s["outbox"]] == [("pending", "REDISPATCH")]
    assert "escalation_sla_expired" in s["history"]
    # second sweep: nothing left to expire
    assert await _run(world, lambda c: rt.expire_escalation(c, world.sr, hours=72)) is None


# ─── auto-assignment / cancellation ──────────────────────────────────────────

async def test_auto_assign_skips_the_releasing_agent_and_is_idempotent(world, monkeypatch):
    from app.modules.assignment.services.auto_assignment_service import AutoAssignmentService

    await _run(world, lambda c: rt.release(c, world.sr, agent_user_id=world.u1))
    seen = {}

    async def fake_select(self, db, **kwargs):
        seen.update(kwargs)
        return world.p2

    monkeypatch.setattr(AutoAssignmentService, "select_agent", fake_select)
    agent = await _run(world, lambda c: rt.auto_assign(c, world.sr))
    assert agent.profile_id == world.p2
    assert seen["exclude_profile_ids"] == [world.p1]
    s = await _state(world)
    assert (s["queue"]["status"], s["queue"]["assigned_to"]) == ("assigned", world.u2)
    assert s["loads"] == {world.p1: 0, world.p2: 1}
    # already assigned: a duplicate outbox run changes nothing
    assert await _run(world, lambda c: rt.auto_assign(c, world.sr)) is None
    assert len([a for a in (await _state(world))["assignments"] if a["status"] == "assigned"]) == 1


async def test_select_agent_honours_exclusions(world):
    from app.modules.assignment.services.auto_assignment_service import AutoAssignmentService

    async def pick(exclude):
        return await _run(world, lambda c: AutoAssignmentService().select_agent(
            c, item_id=world.sr, item_type="service_request",
            item_data={"workflow_code": WORKFLOW, "entity_code": ENTITY},
            entity_type="entity", entity_code=ENTITY, exclude_profile_ids=exclude))

    first = await pick([])
    assert first in (world.p1, world.p2), "both fixture agents are available CNEDOGE agents"
    others = [p for p in (world.p1, world.p2) if p != first]
    everyone = [r["id"] for r in await _run(world, lambda c: c.fetch(
        """SELECT ap.id FROM agent_profiles ap JOIN entities e ON e.id = ap.entity_id
           WHERE e.code = $1""", ENTITY))]
    assert await pick([first]) != first
    assert await pick([p for p in everyone if p != others[0]]) == others[0]
    assert await pick(everyone) is None


async def test_close_work_on_cancel(world):
    c = await world.connect()
    try:
        async with c.transaction():
            await c.execute("UPDATE service_requests SET status = 'CANCELLED' WHERE id = $1", world.sr)
            await rt.close_work(c, world.sr, by_user_id=world.citizen, note="cancelled by citizen")
    finally:
        await c.close()
    s = await _state(world)
    assert s["queue"]["status"] == "cancelled"
    assert [a["status"] for a in s["assignments"]] == ["cancelled"]
    assert s["loads"][world.p1] == 0

