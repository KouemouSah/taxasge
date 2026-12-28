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
