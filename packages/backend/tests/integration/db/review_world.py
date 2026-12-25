# -*- coding: utf-8 -*-
"""Shared world for the review-lifecycle DB tests (phase 8, P8-2).

The tests using it COMMIT their data: the races they check need several
connections to see the same rows. Every test creates its own citizen, two
CNEDOGE agents and one request with fresh ids (``p82-…@fixture.invalid``),
plus optional extra requests, a batch and appointment reservations, and
deletes them afterwards, so they stay independent of fixtures.sql and of
each other. The ``world`` fixture is in this folder's conftest.py.
"""

import asyncio
from typing import List, Optional
from uuid import UUID, uuid4

import asyncpg
import pytest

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
        self.extra_srs: List[UUID] = []
        self.batch: Optional[UUID] = None

    async def connect(self) -> asyncpg.Connection:
        return await asyncpg.connect(self.url)

    @property
    def all_srs(self) -> List[UUID]:
        return [self.sr] + self.extra_srs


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
    srs = w.all_srs
    await c.execute("DELETE FROM service_request_history WHERE service_request_id = ANY($1::uuid[])", srs)
    await c.execute("DELETE FROM assignment_outbox WHERE service_request_id = ANY($1::uuid[])", srs)
    await c.execute("DELETE FROM appointment_reservations WHERE service_request_id = ANY($1::uuid[])", srs)
    await c.execute(
        "DELETE FROM agent_work_queue WHERE item_type = 'service_request' AND item_id = ANY($1::uuid[])", srs
    )
    await c.execute("DELETE FROM assignments WHERE item_id = ANY($1::uuid[])", srs)
    if w.batch:
        await c.execute("DELETE FROM batch_request_items WHERE batch_id = $1", w.batch)
    await c.execute("DELETE FROM service_requests WHERE id = ANY($1::uuid[])", srs)
    if w.batch:
        await c.execute("DELETE FROM batch_requests WHERE id = $1", w.batch)
    await c.execute("DELETE FROM agent_workflow_proficiency WHERE agent_profile_id = ANY($1::uuid[])", profiles)
    await c.execute("DELETE FROM agent_workloads WHERE agent_profile_id = ANY($1::uuid[])", profiles)
    await c.execute("DELETE FROM agent_profiles WHERE id = ANY($1::uuid[])", profiles)
    await c.execute("DELETE FROM users WHERE id = ANY($1::uuid[])", [w.citizen, w.u1, w.u2])


async def _state(w: World, sr: Optional[UUID] = None) -> dict:
    sr_id = sr or w.sr
    c = await w.connect()
    try:
        row = await c.fetchrow(
            "SELECT status::text AS status, assigned_to, escalated, escalated_by, payment_status "
            "FROM service_requests WHERE id = $1",
            sr_id,
        )
        q = await c.fetchrow(
            "SELECT status, assigned_to, escalated, priority_score FROM agent_work_queue "
            "WHERE item_type = 'service_request' AND item_id = $1",
            sr_id,
        )
        a = await c.fetch(
            "SELECT agent_profile_id, status::text AS status, reassigned_to_profile_id FROM assignments "
            "WHERE item_id = $1 ORDER BY created_at, assigned_at",
            sr_id,
        )
        loads = {r["agent_profile_id"]: r["current_assignments"] for r in await c.fetch(
            "SELECT agent_profile_id, current_assignments FROM agent_workloads "
            "WHERE agent_profile_id = ANY($1::uuid[])", [w.p1, w.p2])}
        history = [r["action"] for r in await c.fetch(
            "SELECT action FROM service_request_history WHERE service_request_id = $1 ORDER BY performed_at, id",
            sr_id)]
        outbox = await c.fetch(
            "SELECT status, event_type FROM assignment_outbox WHERE service_request_id = $1", sr_id
        )
        return {"sr": row, "queue": q, "assignments": a, "loads": loads,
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
