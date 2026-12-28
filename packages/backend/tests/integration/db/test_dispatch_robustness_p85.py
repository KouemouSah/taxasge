# -*- coding: utf-8 -*-
"""Dispatch robustness at scale against Postgres (P8-5).

Each test runs in the rolled-back transaction of the ``conn`` fixture.
"""

from pathlib import Path
from uuid import UUID, uuid4

import asyncpg
import pytest
import pytest_asyncio

from app.modules.assignment.services.auto_assignment_service import AutoAssignmentService
from app.modules.service_requests.services import request_transitions as transitions
from tests.integration.db.scope_scene import Scene

pytestmark = pytest.mark.asyncio

WF = "CONTRATO_OBRA"
MIGRATION_368 = Path(__file__).resolve().parents[3] / "database" / "migrations" / "368_unique_open_assignment_per_item.sql"


@pytest_asyncio.fixture
async def scene(conn):
    s = Scene(conn)
    s.main = await s.site("TESORO", main=True)
    for name in ("a", "b", "c"):
        await s.person(name, entity="TESORO", location=s.main)
    return s


async def _request(s: Scene, name, status="UNDER_REVIEW"):
    rid = uuid4()
    citizen = await s.person(f"cit-{name}", profile=False, role="citizen")
    await s.conn.execute(
        """INSERT INTO service_requests (id, user_id, workflow_code, entity_code, status, payment_status,
                                         entity_location_id)
           VALUES ($1, $2, $3, 'TESORO', $4::service_request_status_enum, 'completed', $5)""",
        rid, UUID(citizen.id), WF, status, s.main,
    )
    await s.conn.execute(
        """INSERT INTO agent_work_queue (item_type, item_id, entity_code, declaration_type, priority_score,
                                         sla_deadline, status)
           VALUES ('service_request', $1, 'TESORO', $2, 0, NOW() + INTERVAL '2 days', 'pending')""",
        rid, WF,
    )
    s.requests[name] = rid
    return rid


async def _give(s: Scene, name, agent):
    rid = await _request(s, name)
    target = await transitions.resolve_agent(s.conn, s.profiles[agent])
    return await transitions.assign(s.conn, rid, target=target, actor_user_id=None, history_action="assigned")


async def _open_count(s: Scene, item_id):
    return await s.conn.fetchval(
        "SELECT count(*) FROM assignments WHERE item_id = $1 AND status IN ('assigned','in_progress','pending_review')",
        item_id)


# ─── P8-5a: one open assignment per item ────────────────────────────────


async def test_a_second_open_assignment_for_an_item_is_impossible(scene):
    await _give(scene, "r", "a")
    with pytest.raises(asyncpg.UniqueViolationError):
        async with scene.conn.transaction():
            await scene.conn.execute(
                """INSERT INTO assignments (item_id, item_type, agent_profile_id, assignment_method, status)
                   VALUES ($1, 'service_request', $2, 'manual', 'assigned')""",
                scene.requests["r"], scene.profiles["b"])
    # a closed one does not count: reassigning keeps exactly one open
    target = await transitions.resolve_agent(scene.conn, scene.profiles["b"])
    await transitions.assign(scene.conn, scene.requests["r"], target=target, actor_user_id=None)
    assert await _open_count(scene, scene.requests["r"]) == 1


async def test_migration_368_keeps_the_holder_and_closes_the_duplicates(scene):
    rid = scene.requests["r"] = await _request(scene, "dup")
    holder = await transitions.resolve_agent(scene.conn, scene.profiles["a"])
    await scene.conn.execute("UPDATE service_requests SET assigned_to = $2 WHERE id = $1", rid, holder.user_id)
    await scene.conn.execute("DROP INDEX uq_assignments_open_item")  # rolled back with the test
    ids = {}
    for agent, age in (("a", 3), ("b", 1), ("c", 2)):
        ids[agent] = await scene.conn.fetchval(
            """INSERT INTO assignments (item_id, item_type, agent_profile_id, assignment_method, status, assigned_at)
               VALUES ($1, 'service_request', $2, 'manual', 'assigned', NOW() - make_interval(hours => $3)) RETURNING id""",
            rid, scene.profiles[agent], age)
    sql = MIGRATION_368.read_text(encoding="utf-8").replace("BEGIN;", "").replace("COMMIT;", "")
    await scene.conn.execute(sql)
    rows = dict(await scene.conn.fetch("SELECT id, status::text FROM assignments WHERE item_id = $1", rid))
    # the holder's row wins over the most recent one
    assert rows == {ids["a"]: "assigned", ids["b"]: "cancelled", ids["c"]: "cancelled"}
    await scene.conn.execute(sql)  # idempotent
    assert await scene.conn.fetchval("SELECT to_regclass('uq_assignments_open_item') IS NOT NULL")


# ─── P8-5a: capacity re-checked under the agent lock ────────────────────


async def test_auto_assign_skips_an_agent_filled_since_the_selection(scene, monkeypatch):
    """The selection reads the load outside the transaction: an agent chosen
    there may have reached capacity meanwhile. The old code assigned anyway."""
    await scene.conn.execute(
        "UPDATE agent_workloads SET max_concurrent_assignments = 1 WHERE agent_profile_id = $1", scene.profiles["a"])
    await _give(scene, "held", "a")  # a is now full
    picks, seen_excludes = [scene.profiles["a"], scene.profiles["b"]], []

    async def fake_select(self, db, **kw):
        seen_excludes.append(list(kw.get("exclude_profile_ids") or []))
        return picks.pop(0) if picks else None

    monkeypatch.setattr(AutoAssignmentService, "select_agent", fake_select)
    rid = await _request(scene, "new")
    target = await transitions.auto_assign(scene.conn, rid)
    assert target.profile_id == scene.profiles["b"]
    assert scene.profiles["a"] in seen_excludes[1]
    assert await scene.conn.fetchval(
        "SELECT count(*) FROM assignments WHERE agent_profile_id = $1 AND status = 'assigned'",
        scene.profiles["a"]) == 1


async def test_auto_assign_leaves_the_request_waiting_when_every_candidate_is_full(scene, monkeypatch):
    await scene.conn.execute(
        "UPDATE agent_workloads SET max_concurrent_assignments = 1 WHERE agent_profile_id = ANY($1::uuid[])",
        [scene.profiles["a"], scene.profiles["b"]])
    await _give(scene, "ha", "a")
    await _give(scene, "hb", "b")

    async def fake_select(self, db, **kw):
        excluded = set(kw.get("exclude_profile_ids") or [])
        return next((p for p in (scene.profiles["a"], scene.profiles["b"]) if p not in excluded), None)

    monkeypatch.setattr(AutoAssignmentService, "select_agent", fake_select)
    rid = await _request(scene, "wait")
    assert await transitions.auto_assign(scene.conn, rid) is None
    assert await scene.conn.fetchval("SELECT assigned_to FROM service_requests WHERE id = $1", rid) is None
    assert await _open_count(scene, rid) == 0


async def test_the_workload_lock_exists_for_an_agent_without_workload_row(scene):
    """No workload row meant no lock at all: concurrent dispatchers were not serialised."""
    await scene.conn.execute("DELETE FROM agent_workloads WHERE agent_profile_id = $1", scene.profiles["c"])
    await _give(scene, "nw", "c")
    assert await scene.conn.fetchval(
        "SELECT current_assignments FROM agent_workloads WHERE agent_profile_id = $1", scene.profiles["c"]) == 1


# ─── P8-5b: the work of an absent or deactivated agent goes back ────────

from datetime import datetime, timedelta, timezone  # noqa: E402

from fastapi import HTTPException  # noqa: E402
from pydantic import ValidationError  # noqa: E402

from app.core.agent_scope import resolve_agent_scope  # noqa: E402
from app.modules.agents.api import profile_routes as PR  # noqa: E402
from app.modules.agents.models.agent import AgentAvailability, AgentWorkloadUpdate  # noqa: E402
from app.modules.assignment.services import agent_availability_service as availability  # noqa: E402


async def _holdings(scene):
    """a holds: one file under review, one waiting for documents, one escalation
    as decider, and an obligation."""
    review = await _give(scene, "rev", "a")
    docs = await _give(scene, "docs", "a")
    await scene.conn.execute(
        "UPDATE service_requests SET status = 'DOCUMENTS_REQUIRED' WHERE id = $1", scene.requests["docs"])
    await scene.conn.execute(
        "UPDATE agent_work_queue SET status = 'waiting_documents' WHERE item_id = $1", scene.requests["docs"])
    await _give(scene, "esc", "a")
    await scene.conn.execute(
        """UPDATE service_requests SET escalated = true, escalated_at = NOW(), escalated_by = $2,
                  escalation_reason = 'second opinion' WHERE id = $1""",
        scene.requests["esc"], UUID(scene.users["b"].id))
    await scene.conn.execute(
        """INSERT INTO assignments (item_id, item_type, agent_profile_id, assignment_method, status)
           VALUES ($1, 'obligation_processing', $2, 'auto', 'assigned')""", uuid4(), scene.profiles["a"])
    return review, docs


async def _assignee(scene, name):
    return await scene.conn.fetchval("SELECT assigned_to FROM service_requests WHERE id = $1", scene.requests[name])


async def test_release_agent_work_sends_files_back_without_barring_the_agent(scene):
    review, docs = await _holdings(scene)
    work = await transitions.release_agent_work(scene.conn, scene.profiles["a"], actor_user_id=None,
                                                reason="on leave")
    assert set(work.released) == {scene.requests["rev"], scene.requests["docs"]}
    assert work.escalated_kept == [scene.requests["esc"]] and work.other_items == 1
    assert await _assignee(scene, "rev") is None and await _assignee(scene, "docs") is None
    closed = dict(await scene.conn.fetchrow(
        "SELECT status::text AS status, reassignment_reason::text AS reason FROM assignments WHERE id = $1", review))
    assert closed == {"status": "reassigned", "reason": "agent_unavailable"}
    # under review: dispatched again; waiting for the citizen: dispatched on re-submission
    outbox = {r["service_request_id"] for r in await scene.conn.fetch(
        "SELECT service_request_id FROM assignment_outbox WHERE status = 'pending'")}
    assert scene.requests["rev"] in outbox and scene.requests["docs"] not in outbox
    assert await scene.conn.fetchval(
        "SELECT status FROM agent_work_queue WHERE item_id = $1", scene.requests["docs"]) == "waiting_documents"
    assert await scene.conn.fetchval(
        "SELECT count(*) FROM service_request_history WHERE service_request_id = $1 AND action = 'unassigned'",
        scene.requests["rev"]) == 1
    # back from leave, the agent may get these files again (cancelled would bar them)
    assert scene.profiles["a"] not in await transitions.excluded_profiles(scene.conn, scene.requests["rev"])
    assert await _assignee(scene, "esc") is not None


def _user(scene, who):
    return scene.users[who]


async def _scope(scene, who):
    return await resolve_agent_scope(scene.conn, scene.users[who])


async def test_making_an_agent_unavailable_through_the_api_releases_their_files(scene):
    """PUT /profiles/{id}/workload always failed (the string 'NOW()' bound as a
    timestamp) and moved nothing."""
    await scene.person("admin", role="admin", role_code="admin", profile=False)
    await _give(scene, "rev", "a")
    until = datetime.now(timezone.utc) + timedelta(days=3)
    result = await PR.update_profile_workload(
        profile_id=str(scene.profiles["a"]), current_user=_user(scene, "admin"), db=scene.conn, _=None,
        scope=await _scope(scene, "admin"),
        update_data=AgentWorkloadUpdate(availability=AgentAvailability.ON_LEAVE, unavailable_until=until,
                                        availability_reason="annual leave"))
    assert result.workload.availability == AgentAvailability.ON_LEAVE
    assert result.workload.workload_status.value == "unavailable"  # trigger
    assert result.released_requests == 1 and await _assignee(scene, "rev") is None
    back = await PR.update_profile_workload(
        profile_id=str(scene.profiles["a"]), current_user=_user(scene, "admin"), db=scene.conn, _=None,
        scope=await _scope(scene, "admin"),
        update_data=AgentWorkloadUpdate(availability=AgentAvailability.AVAILABLE))
    assert back.released_requests == 0
    assert back.workload.unavailable_until is None and back.workload.availability_reason is None


async def test_workload_update_writes_configuration_only(scene):
    assert {"current_assignments", "capacity_percentage", "workload_status"}.isdisjoint(
        AgentWorkloadUpdate.model_fields)
    with pytest.raises(ValidationError):
        AgentWorkloadUpdate(availability=AgentAvailability.AVAILABLE,
                            unavailable_until=datetime.now(timezone.utc) + timedelta(days=1))
    with pytest.raises(ValidationError):  # an end date alone describes no absence
        AgentWorkloadUpdate(unavailable_until=datetime.now(timezone.utc) + timedelta(days=1))
    with pytest.raises(ValidationError):  # already over
        AgentWorkloadUpdate(availability=AgentAvailability.ON_LEAVE,
                            unavailable_until=datetime.now(timezone.utc) - timedelta(hours=1))
    assert AgentWorkloadUpdate(availability=AgentAvailability.ON_LEAVE,
                               unavailable_until=datetime.now(timezone.utc) + timedelta(days=1))
    for bad in (0, 101):  # the web form's bounds
        with pytest.raises(ValidationError):
            AgentWorkloadUpdate(max_concurrent_assignments=bad)


async def test_deactivation_is_scoped_and_releases_the_files(scene):
    await scene.person("sup_ayunt", entity="AYUNTAMIENTO", supervisor=True)
    await scene.person("admin", role="admin", role_code="admin", profile=False)
    await _give(scene, "rev", "a")
    with pytest.raises(HTTPException) as exc:  # another entity's supervisor
        await PR.deactivate_profile(profile_id=str(scene.profiles["a"]), reason="x",
                                    current_user=_user(scene, "sup_ayunt"), db=scene.conn, _=None,
                                    scope=await _scope(scene, "sup_ayunt"))
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await PR.reactivate_profile(profile_id=str(scene.profiles["a"]), current_user=_user(scene, "sup_ayunt"),
                                    _perm=None, db=scene.conn, scope=await _scope(scene, "sup_ayunt"))
    assert exc.value.status_code == 404
    res = await PR.deactivate_profile(profile_id=str(scene.profiles["a"]), reason="left",
                                      current_user=_user(scene, "admin"), db=scene.conn, _=None,
                                      scope=await _scope(scene, "admin"))
    assert res["released_requests"] == 1 and await _assignee(scene, "rev") is None


# ─── P8-5c: availability sweep ──────────────────────────────────────────


async def test_sweep_ends_past_absences_only(scene):
    past, future = datetime.now(timezone.utc) - timedelta(hours=1), datetime.now(timezone.utc) + timedelta(days=1)
    for agent, until in (("a", past), ("b", future)):
        await scene.conn.execute(
            """UPDATE agent_workloads SET availability = 'on_leave', unavailable_until = $2,
                      availability_reason = 'leave' WHERE agent_profile_id = $1""", scene.profiles[agent], until)
    assert await availability.restore_ended_absences(scene.conn) >= 1
    rows = dict(await scene.conn.fetch(
        "SELECT agent_profile_id, availability::text FROM agent_workloads WHERE agent_profile_id = ANY($1::uuid[])",
        [scene.profiles["a"], scene.profiles["b"]]))
    assert rows == {scene.profiles["a"]: "available", scene.profiles["b"]: "on_leave"}


async def test_sweep_releases_work_still_held_by_an_inactive_agent(scene):
    """Deactivated outside the API (or a release interrupted): the safety net."""
    await _give(scene, "rev", "c")
    await scene.conn.execute("UPDATE agent_profiles SET is_active = false WHERE id = $1", scene.profiles["c"])
    stats = await availability.run_availability_sweep(scene.conn)
    assert stats["released"] >= 1 and await _assignee(scene, "rev") is None
    again = await availability.release_absent_agents_work(scene.conn)
    assert again == {"agents": 0, "released": 0}  # nothing left: the sweep is idempotent


# ─── P8-5d: one rebalance at a time, files only to agents who may hold them ──

import json as _json  # noqa: E402
import os  # noqa: E402

from app.modules.assignment.api import supervisor_routes as SR  # noqa: E402
from app.modules.assignment.services import workload_rebalance_service as rebalance  # noqa: E402


def _only(scene, *names):
    ids = [scene.profiles[n] for n in names]

    def condition(alias, params):
        params.append(ids)
        return f"{alias}.id = ANY(${len(params)}::uuid[])"
    return condition


async def _holder(scene, request_id):
    return await scene.conn.fetchval(
        "SELECT agent_profile_id FROM assignments WHERE item_id = $1 AND status = 'assigned'", UUID(request_id))


async def test_rebalance_moves_files_only_to_agents_who_may_hold_them(scene):
    """d (another site, workflow specialist) must never receive a file of the
    main site; b (specialist of the site, idle) is preferred to c, listed
    first because underloaded agents come by decreasing load."""
    second = await scene.site("TESORO", main=False)
    await scene.person("d", entity="TESORO", location=second)
    for agent in ("b", "d"):
        await scene.conn.execute("UPDATE agent_profiles SET specializations = $2::jsonb WHERE id = $1",
                                 scene.profiles[agent], _json.dumps([WF]))
    for i in range(8):
        await _give(scene, f"load{i}", "a")
    await _give(scene, "c-own", "c")  # a=8, c=1, b=0, d=0: avg 2.25, underloaded c, b, d
    out = await rebalance.rebalance_entity_workload(None, scene.conn, None,
                                                     agent_condition=_only(scene, "a", "b", "c", "d"))
    holders = [await _holder(scene, d["request_id"]) for d in out["details"]]
    assert holders and holders[0] == scene.profiles["b"]  # the specialist first
    assert set(holders) <= {scene.profiles["b"], scene.profiles["c"]}  # never d
    assert await scene.conn.fetchval(
        "SELECT count(*) FROM assignments WHERE agent_profile_id = $1 AND status = 'assigned'",
        scene.profiles["d"]) == 0


async def test_only_one_rebalance_runs_at_a_time(scene):
    other = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
    try:
        assert await other.fetchval("SELECT pg_try_advisory_lock(hashtext($1))", rebalance.REBALANCE_LOCK)
        for i in range(4):
            await _give(scene, f"busy{i}", "a")
        out = await rebalance.rebalance_entity_workload(None, scene.conn, None,
                                                         agent_condition=_only(scene, "a", "b", "c"))
        assert out["busy"] and out["reassignments_made"] == 0
        await scene.person("sup", entity="TESORO", supervisor=True)
        with pytest.raises(HTTPException) as exc:
            await SR.rebalance_workload(current_user=scene.users["sup"], db=scene.conn, _=None)
        assert exc.value.status_code == 409
    finally:
        await other.execute("SELECT pg_advisory_unlock_all()")
        await other.close()
    # lock released: the same call now runs (and frees the lock it took)
    out = await rebalance.rebalance_entity_workload(None, scene.conn, None,
                                                     agent_condition=_only(scene, "a", "b", "c"))
    assert not out.get("busy") and out["reassignments_made"] >= 1
    other = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
    try:  # released by the run: another session can take it
        assert await other.fetchval("SELECT pg_try_advisory_lock(hashtext($1))", rebalance.REBALANCE_LOCK)
    finally:
        await other.execute("SELECT pg_advisory_unlock_all()")
        await other.close()


# ─── P8-5e: a stalled assignment is reported once per period ────────────

from app.modules.service_requests.services.escalation_sla_service import EscalationSLAService  # noqa: E402


async def test_stalled_assignment_notice_is_sent_once_then_reminded(scene, monkeypatch):
    """Every run (every 2h, on every instance) re-sent the same notice."""
    await scene.person("sup", entity="TESORO", supervisor=True)
    sent = []

    async def fake_send(self, email, subject, html):
        sent.append((email, subject, html))

    async def fake_supervisors(self, db, entity_code):
        return ["sup@example.test"] if entity_code == "TESORO" else []

    monkeypatch.setattr(EscalationSLAService, "_send_email_async", fake_send)
    monkeypatch.setattr(EscalationSLAService, "_get_entity_supervisor_emails", fake_supervisors)
    slow = await _give(scene, "slow", "a")
    fresh = await _give(scene, "fresh", "b")
    for aid, hours in ((slow, 30), (fresh, 1)):
        await scene.conn.execute(
            """UPDATE assignments SET status = 'in_progress', assigned_at = NOW() - make_interval(hours => $2 + 1),
                      started_at = NOW() - make_interval(hours => $2)
               WHERE id = $1""", aid, hours)
    # another item type, stalled as well: not a service request, not reported here
    await scene.conn.execute(
        """INSERT INTO assignments (item_id, item_type, agent_profile_id, assignment_method, status,
                                    assigned_at, started_at)
           VALUES ($1, 'obligation_processing', $2, 'auto', 'in_progress',
                   NOW() - INTERVAL '31 hours', NOW() - INTERVAL '30 hours')""",
        uuid4(), scene.profiles["c"])
    service = EscalationSLAService()

    assert await service._process_stalled_assignments(scene.conn) == 1
    assert len(sent) == 1 and sent[0][1].startswith("[ALERTA] 1 ")  # one notice, one row
    assert await service._process_stalled_assignments(scene.conn) == 0  # already reported
    assert len(sent) == 1
    await scene.conn.execute(
        "UPDATE assignments SET stalled_notified_at = NOW() - INTERVAL '25 hours' WHERE id = $1", slow)
    assert await service._process_stalled_assignments(scene.conn) == 1  # daily reminder
    assert len(sent) == 2


async def test_stalled_notice_escapes_agent_names(scene):
    html = EscalationSLAService()._build_stalled_assignment_email([{
        "reference": "R-1", "workflow_code": WF, "agent_name": "<img src=x onerror=alert(1)>",
        "status": "in_progress", "reason": "Processing > 24h", "urgency": "high", "started_at": None,
    }])
    assert "<img" not in html and "&lt;img" in html
