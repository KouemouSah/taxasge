# -*- coding: utf-8 -*-
"""Scene of the scope tests against Postgres (P8-3, P8-3b): users, agent
profiles, sites and escalated requests created in the rolled-back
transaction of the ``conn`` fixture, with fresh ids per test."""

from types import SimpleNamespace
from uuid import UUID, uuid4


class Scene:
    """Users, profiles and escalated requests of one test (ids are fresh)."""

    def __init__(self, conn):
        self.conn = conn
        self.tag = uuid4().hex[:8]
        self.users = {}
        self.profiles = {}
        self.requests = {}

    async def entity(self, code: str) -> UUID:
        eid = await self.conn.fetchval("SELECT id FROM entities WHERE code = $1", code)
        assert eid, f"entity {code} missing from the seeded catalogue"
        return eid

    async def person(self, name: str, *, entity: str = None, ministry: int = None,
                     supervisor: bool = False, profile: bool = True, role: str = "agent",
                     location: UUID = None, role_code: str = "citizen"):
        uid = uuid4()
        role_id = await self.conn.fetchval("SELECT id FROM roles WHERE code = $1", role_code)
        assert role_id, f"role {role_code} missing"
        await self.conn.execute(
            """INSERT INTO users (id, email, password_hash, first_name, last_name, role, role_id, status)
               VALUES ($1, $2, '!no-login', $3, 'P83', $4::user_role_enum, $5, 'active')""",
            uid, f"p83-{self.tag}-{name}@fixture.invalid", name, role, role_id,
        )
        if profile:
            pid = await self.conn.fetchval(
                """INSERT INTO agent_profiles (user_id, agent_type, entity_id, ministry_id, is_supervisor, is_active,
                                               entity_location_id)
                   VALUES ($1, $2, $3, $4, $5, true, $6) RETURNING id""",
                uid, "ministry_agent" if ministry else "entity_agent",
                await self.entity(entity) if entity else None, ministry, supervisor, location,
            )
            await self.conn.execute(
                "INSERT INTO agent_workloads (agent_profile_id, agent_id) VALUES ($1, $2)", pid, uid)
            self.profiles[name] = pid
        self.users[name] = SimpleNamespace(id=str(uid), role=role, email=f"{name}@fixture.invalid")
        return self.users[name]

    async def site(self, entity: str, main: bool) -> UUID:
        lid = await self.conn.fetchval(
            "SELECT id FROM entity_locations WHERE entity_code = $1 AND is_main_office = $2 ORDER BY id LIMIT 1",
            entity, main)
        assert lid, f"no {'main' if main else 'secondary'} site for {entity}"
        return lid

    async def escalated(self, name: str, workflow: str, entity: str, by: str, location: UUID = None):
        rid = uuid4()
        citizen = await self.person(f"cit-{name}", profile=False, role="citizen")
        await self.conn.execute(
            """INSERT INTO service_requests (id, user_id, workflow_code, entity_code, status, payment_status,
                                             escalated, escalated_at, escalated_by, escalation_reason,
                                             entity_location_id)
               VALUES ($1, $2, $3, $4, 'UNDER_REVIEW', 'completed', true, NOW(), $5, 'needs a second look', $6)""",
            rid, UUID(citizen.id), workflow, entity, UUID(self.users[by].id), location,
        )
        await self.conn.execute(
            """INSERT INTO service_request_history (service_request_id, action, previous_status, new_status,
                                                    performed_by, comment)
               VALUES ($1, 'escalated', 'UNDER_REVIEW', 'UNDER_REVIEW', $2, 'needs a second look')""",
            rid, UUID(self.users[by].id),
        )
        await self.conn.execute(
            """INSERT INTO agent_work_queue (item_type, item_id, entity_code, declaration_type, priority_score,
                                             sla_deadline, status, escalated, escalated_by)
               VALUES ('service_request', $1, $2, $3, 0, NOW() + INTERVAL '2 days', 'escalated', true, $4)""",
            rid, entity, workflow, UUID(self.users[by].id),
        )
        self.requests[name] = rid
        return rid
