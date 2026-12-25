# -*- coding: utf-8 -*-
"""Supervisor authorization and scope against Postgres (P8-3).

BOLA matrix per route on the seeded entity tree, everything in the rolled-back
transaction of the ``conn`` fixture:

    CNEDOGE (parent) ── CNEDOGE_PASAPORTE (PASAPORTE_*) ── CNEDOGE_RESIDENCIA
    DGT (CONDUCIR_*)          TESORO + MIN_HACIENDA (ministry 91)

Actors: supervisors of CNEDOGE_PASAPORTE, CNEDOGE (parent), DGT, a ministry-91
supervisor without entity, plain agents, a supervisor who escalated a file.
"""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import BackgroundTasks, HTTPException

from app.core.errors import ErrorCode
from app.modules.assignment.api import supervisor_routes as routes
from app.modules.assignment.repositories.workload_repository import get_workload_repository

pytestmark = pytest.mark.asyncio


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
                     location: UUID = None):
        uid = uuid4()
        role_id = await self.conn.fetchval("SELECT id FROM roles WHERE code = 'citizen'")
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


@pytest_asyncio.fixture
async def scene(conn):
    s = Scene(conn)
    await s.person("sup_pas", entity="CNEDOGE_PASAPORTE", supervisor=True)
    await s.person("sup_parent", entity="CNEDOGE", supervisor=True)
    await s.person("sup_dgt", entity="DGT", supervisor=True)
    await s.person("sup_min91", ministry=91, supervisor=True)
    await s.person("agent_pas", entity="CNEDOGE_PASAPORTE")
    await s.person("agent_pas2", entity="CNEDOGE_PASAPORTE")
    await s.person("agent_res", entity="CNEDOGE_RESIDENCIA")
    await s.person("agent_dgt", entity="DGT")
    await s.person("no_profile", profile=False)
    await s.escalated("pas", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas")
    await s.escalated("dgt", "CONDUCIR_NUEVO", "DGT", by="agent_dgt")
    # BUNDLE_PAYMENT needs a commercial license (bundle integrity check): a
    # TESORO request on another workflow is in ministry 91's scope by entity
    await s.escalated("tesoro", "CONTRATO_OBRA", "TESORO", by="agent_dgt")
    await s.escalated("own", "PASAPORTE_RENOVACION", "CNEDOGE_PASAPORTE", by="sup_pas")
    return s


async def _listed(scene, who) -> set:
    items = await routes.list_escalations(status_filter=None, include_resolved=False, page=1, page_size=100,
                                          current_user=scene.users[who], db=scene.conn, _=None)
    return {i.id for i in items} & set(scene.requests.values())


async def test_escalation_list_follows_the_entity_tree(scene):
    r = scene.requests
    assert await _listed(scene, "sup_pas") == {r["pas"], r["own"]}
    assert await _listed(scene, "sup_parent") == {r["pas"], r["own"]}      # child entity
    assert await _listed(scene, "sup_dgt") == {r["dgt"]}
    # ministry supervisor without entity: TESORO + MIN_HACIENDA only (was: everything)
    assert await _listed(scene, "sup_min91") == {r["tesoro"]}


@pytest.mark.parametrize("who", ["agent_pas", "no_profile"])
async def test_escalation_views_need_a_supervisor(scene, who):
    with pytest.raises(HTTPException) as exc:
        await _listed(scene, who)
    assert exc.value.status_code == 403
    out = await routes.get_escalation_count(current_user=scene.users[who], db=scene.conn, _=None)
    assert out == {"count": 0}


async def test_count_and_stats_run_scoped(scene):
    count = (await routes.get_escalation_count(current_user=scene.users["sup_dgt"], db=scene.conn, _=None))["count"]
    stats = await routes.get_escalation_stats(current_user=scene.users["sup_dgt"], db=scene.conn, _=None)
    assert count >= 1 and stats.total == count and stats.pending >= 1
    pas = await routes.get_escalation_stats(current_user=scene.users["sup_pas"], db=scene.conn, _=None)
    assert pas.total >= 2


async def _reject(scene, who, key):
    return await routes.supervisor_reject(
        queue_id=scene.requests[key],
        request_data=routes.SupervisorRejectRequest(rejection_reason="documents forged"),
        background_tasks=BackgroundTasks(), current_user=scene.users[who], db=scene.conn, _=None)


async def _status(scene, key) -> str:
    return await scene.conn.fetchval("SELECT status::text FROM service_requests WHERE id = $1",
                                     scene.requests[key])


async def test_supervisor_of_another_entity_gets_404(scene):
    with pytest.raises(HTTPException) as exc:
        await _reject(scene, "sup_dgt", "pas")
    assert exc.value.status_code == 404
    assert await _status(scene, "pas") == "UNDER_REVIEW"


async def test_plain_agent_cannot_decide_even_in_scope(scene):
    with pytest.raises(HTTPException) as exc:
        await _reject(scene, "agent_pas2", "pas")
    assert exc.value.status_code == 403 and exc.value.error_code is ErrorCode.SUPERVISOR_REQUIRED
    assert await _status(scene, "pas") == "UNDER_REVIEW"


async def test_parent_entity_supervisor_decides_child_escalation(scene):
    out = await _reject(scene, "sup_parent", "pas")
    assert out["new_status"] == "REJECTED"


async def test_four_eyes_on_own_escalation(scene):
    """sup_pas escalated 'own': every handling path is refused under the row
    lock, nothing changes; another supervisor of the scope can decide."""
    me = scene.users["sup_pas"]
    rid = scene.requests["own"]
    calls = [
        lambda: _reject(scene, "sup_pas", "own"),
        lambda: routes.supervisor_approve(queue_id=rid, request_data=routes.SupervisorApproveRequest(notes="ok"),
                                          background_tasks=BackgroundTasks(), current_user=me,
                                          db=scene.conn, _=None),
        lambda: routes.resolve_escalation(queue_id=rid,
                                          request_data=routes.ResolveEscalationRequest(resolution_notes="go ahead"),
                                          current_user=me, db=scene.conn, _=None),
        lambda: routes.assign_escalation(queue_id=rid, agent_id=scene.profiles["agent_pas2"],
                                         current_user=me, db=scene.conn, _=None),
    ]
    for call in calls:
        with pytest.raises(HTTPException) as exc:
            await call()
        assert exc.value.status_code == 403 and exc.value.error_code is ErrorCode.OWN_ESCALATION
    row = await scene.conn.fetchrow(
        "SELECT status::text AS status, escalated, assigned_to FROM service_requests WHERE id = $1", rid)
    assert (row["status"], row["escalated"], row["assigned_to"]) == ("UNDER_REVIEW", True, None)
    bulk = await routes.bulk_escalation_action(
        body=routes.BulkEscalationAction(request_ids=[rid], action="reject", rejection_reason="documents forged"),
        background_tasks=BackgroundTasks(), current_user=me, db=scene.conn, _=None)
    assert bulk["processed"] == 0 and bulk["failed"] == [str(rid)]

    assert (await _reject(scene, "sup_parent", "own"))["new_status"] == "REJECTED"


async def test_assign_targets(scene):
    rid = scene.requests["pas"]
    sup = scene.users["sup_parent"]
    # agent of another entity: not found for this supervisor
    with pytest.raises(HTTPException) as exc:
        await routes.assign_escalation(queue_id=rid, agent_id=scene.profiles["agent_dgt"],
                                       current_user=sup, db=scene.conn, _=None)
    assert exc.value.status_code == 404 and exc.value.error_code is ErrorCode.AGENT_NOT_FOUND
    # sibling child entity: in the supervisor's scope, but cannot open a passport file
    with pytest.raises(HTTPException) as exc:
        await routes.assign_escalation(queue_id=rid, agent_id=scene.profiles["agent_res"],
                                       current_user=sup, db=scene.conn, _=None)
    assert exc.value.status_code == 409 and exc.value.error_code is ErrorCode.TARGET_AGENT_OUT_OF_SCOPE
    out = await routes.assign_escalation(queue_id=rid, agent_id=scene.profiles["agent_pas2"],
                                         current_user=sup, db=scene.conn, _=None)
    assert out["assigned_to"] == scene.users["agent_pas2"].id


async def test_bulk_action_mixes_scopes(scene):
    r = scene.requests
    out = await routes.bulk_escalation_action(
        body=routes.BulkEscalationAction(request_ids=[r["pas"], r["dgt"]], action="reject",
                                         rejection_reason="documents forged"),
        background_tasks=BackgroundTasks(), current_user=scene.users["sup_pas"], db=scene.conn, _=None)
    assert out["processed"] == 1 and out["failed"] == [str(r["dgt"])]
    assert await _status(scene, "dgt") == "UNDER_REVIEW"


async def test_takeover_checks_request_and_target(scene):
    """Single reassign of a non-escalated request held by agent_pas."""
    rid = uuid4()
    citizen = await scene.person("cit-takeover", profile=False, role="citizen")
    await scene.conn.execute(
        """INSERT INTO service_requests (id, user_id, workflow_code, entity_code, status, payment_status,
                                         assigned_to, assigned_at)
           VALUES ($1, $2, 'PASAPORTE_NUEVO', 'CNEDOGE_PASAPORTE', 'UNDER_REVIEW', 'completed', $3, NOW())""",
        rid, UUID(citizen.id), UUID(scene.users["agent_pas"].id))
    body = routes.ReassignRequestBody(target_agent_id=scene.profiles["agent_res"], reason="sick")
    with pytest.raises(HTTPException) as exc:
        await routes.reassign_request(request_id=rid, body=body, current_user=scene.users["sup_parent"],
                                      db=scene.conn, _=None)
    assert exc.value.status_code == 409
    with pytest.raises(HTTPException) as exc:
        await routes.reassign_request(request_id=rid, body=body, current_user=scene.users["sup_dgt"],
                                      db=scene.conn, _=None)
    assert exc.value.status_code == 404
    out = await routes.reassign_request(
        request_id=rid, body=routes.ReassignRequestBody(target_agent_id=scene.profiles["agent_pas2"]),
        current_user=scene.users["sup_parent"], db=scene.conn, _=None)
    assert out["success"] is True


async def test_agent_routes_and_lists_are_scoped(scene):
    with pytest.raises(HTTPException) as exc:
        await routes.get_agent_assignments(agent_profile_id=scene.profiles["agent_dgt"],
                                           current_user=scene.users["sup_pas"], db=scene.conn, _=None)
    assert exc.value.status_code == 404
    assert await routes.get_agent_assignments(agent_profile_id=scene.profiles["agent_pas"],
                                              current_user=scene.users["sup_parent"], db=scene.conn,
                                              _=None) == []

    agents = await routes.list_agents(include_unavailable=True, entity_location_id=None,
                                      current_user=scene.users["sup_parent"], db=scene.conn, _=None)
    ids = {a.agent_profile_id for a in agents}
    assert {scene.profiles["agent_pas"], scene.profiles["agent_res"]} <= ids     # child entities
    assert scene.profiles["agent_dgt"] not in ids
    nobody = await routes.list_agents(include_unavailable=True, entity_location_id=None,
                                      current_user=scene.users["no_profile"], db=scene.conn, _=None)
    assert nobody == []                                                           # was: every agent


async def test_workload_repository_entity_ids_filter(scene):
    repo = get_workload_repository(scene.conn)
    assert await repo.get_available_agents(scene.conn, max_workload_pct=100, entity_ids=[]) == []
    only_dgt = await repo.get_available_agents(scene.conn, max_workload_pct=100,
                                               entity_ids=[await scene.entity("DGT")])
    assert scene.profiles["agent_dgt"] in {a.agent_profile_id for a in only_dgt}
    assert scene.profiles["agent_pas"] not in {a.agent_profile_id for a in only_dgt}
    empty = await repo.get_workload_balance_report(scene.conn, entity_ids=[])
    assert empty.total_agents == 0
    pas = [await scene.entity("CNEDOGE_PASAPORTE")]
    second = await scene.site("CNEDOGE_PASAPORTE", False)
    site = await repo.get_workload_balance_report(scene.conn, entity_ids=pas, location_id=second)
    await scene.person("agent_second", entity="CNEDOGE_PASAPORTE", location=second)
    after = await repo.get_workload_balance_report(scene.conn, entity_ids=pas, location_id=second)
    whole = await repo.get_workload_balance_report(scene.conn, entity_ids=pas)
    assert after.total_agents == site.total_agents + 1
    assert whole.total_agents > after.total_agents          # agents of other sites / no site left out


async def test_dead_letters_list_and_retry_are_scoped(scene):
    ids = {}
    for key, wf, ent in (("pas", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE"), ("dgt", "CONDUCIR_NUEVO", "DGT")):
        ids[key] = await scene.conn.fetchval(
            """INSERT INTO assignment_outbox (service_request_id, workflow_code, entity_code, status, retry_count)
               VALUES ($1, $2, $3, 'dead_letter', 5) RETURNING id""",
            scene.requests[key], wf, ent)
    listed = {r["id"] for r in await routes.get_dead_letters(current_user=scene.users["sup_pas"],
                                                             db=scene.conn, _=None)}
    assert ids["pas"] in listed and ids["dgt"] not in listed
    with pytest.raises(HTTPException) as exc:
        await routes.retry_dead_letter(item_id=ids["dgt"], current_user=scene.users["sup_pas"],
                                       db=scene.conn, _=None)
    assert exc.value.status_code == 404
    out = await routes.retry_dead_letter(item_id=ids["pas"], current_user=scene.users["sup_pas"],
                                         db=scene.conn, _=None)
    assert out["id"] == str(ids["pas"])
    statuses = dict(await scene.conn.fetch(
        "SELECT id, status FROM assignment_outbox WHERE id = ANY($1::uuid[])", list(ids.values())))
    assert statuses == {ids["pas"]: "pending", ids["dgt"]: "dead_letter"}


async def test_skills_gap_counts_demand_by_workflow(scene):
    """agent_work_queue.item_type is 'service_request': demand now comes from
    the request's workflow (the old query grouped by item_type)."""
    rows = await routes.get_skills_gap(current_user=scene.users["sup_pas"], db=scene.conn, _=None)
    by_wf = {r["workflow_code"]: r for r in rows}
    assert "service_request" not in by_wf
    # escalated queue rows are not pending demand; add one pending item
    await scene.conn.execute(
        "UPDATE agent_work_queue SET status = 'pending' WHERE item_type = 'service_request' AND item_id = $1",
        scene.requests["pas"])
    rows = await routes.get_skills_gap(current_user=scene.users["sup_pas"], db=scene.conn, _=None)
    assert {r["workflow_code"] for r in rows} >= {"PASAPORTE_NUEVO"}
    assert "CONDUCIR_NUEVO" not in {r["workflow_code"] for r in rows}


async def test_proficiency_and_export_run_scoped(scene):
    page = await routes.get_proficiency_overview(page=1, page_size=20, current_user=scene.users["sup_min91"],
                                                 db=scene.conn, _=None)
    assert page.total >= 0
    resp = await routes.export_assignments(format="csv", period_days=30, agent_id=None, current_user=scene.users["sup_dgt"],
                                           db=scene.conn, _=None)
    assert resp.status_code == 200


async def test_rebalance_never_moves_a_file_to_an_agent_who_cannot_open_it(scene):
    """sup_parent supervises CNEDOGE and its children: agent_pas (4 passport
    files) is overloaded, agent_res (residence desk, 0 files) is the only
    underloaded agent. Moving a passport file to agent_res would leave it with
    someone who cannot open it: the move is skipped."""
    held = []
    for holder, n in (("agent_pas", 4), ("agent_pas2", 3)):
        for _ in range(n):
            rid = uuid4()
            citizen = await scene.person(f"cit-rb-{uuid4().hex[:6]}", profile=False, role="citizen")
            await scene.conn.execute(
                """INSERT INTO service_requests (id, user_id, workflow_code, entity_code, status, payment_status,
                                                 assigned_to, assigned_at)
                   VALUES ($1, $2, 'PASAPORTE_NUEVO', 'CNEDOGE_PASAPORTE', 'UNDER_REVIEW', 'completed', $3, NOW())""",
                rid, UUID(citizen.id), UUID(scene.users[holder].id))
            await scene.conn.execute(
                """INSERT INTO assignments (item_id, item_type, agent_profile_id, assignment_method, status)
                   VALUES ($1, 'service_request', $2, 'auto', 'assigned')""",
                rid, scene.profiles[holder])
            if holder == "agent_pas":
                held.append(rid)
    out = await routes.rebalance_workload(current_user=scene.users["sup_parent"], db=scene.conn, _=None)
    assert out.reassignments_made == 0
    holders = {r["assigned_to"] for r in await scene.conn.fetch(
        "SELECT assigned_to FROM service_requests WHERE id = ANY($1::uuid[])", held)}
    assert holders == {UUID(scene.users["agent_pas"].id)}


async def test_site_supervisor_is_held_to_the_site(scene):
    """A CNEDOGE_PASAPORTE supervisor posted at a secondary site sees and
    decides the escalations of that site only (the dashboard's site rule);
    the main-office supervisor keeps every site."""
    main, second = await scene.site("CNEDOGE_PASAPORTE", True), await scene.site("CNEDOGE_PASAPORTE", False)
    await scene.person("sup_site", entity="CNEDOGE_PASAPORTE", supervisor=True, location=second)
    await scene.person("agent_main", entity="CNEDOGE_PASAPORTE", location=main)
    at_second = await scene.escalated("at_second", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas",
                                      location=second)
    at_main = await scene.escalated("at_main", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas",
                                    location=main)
    assert await _listed(scene, "sup_site") == {at_second}
    assert {at_second, at_main, scene.requests["pas"]} <= await _listed(scene, "sup_pas")
    with pytest.raises(HTTPException) as exc:
        await _reject(scene, "sup_site", "at_main")
    assert exc.value.status_code == 404
    # an agent bound to the main site cannot take a file of the secondary site
    with pytest.raises(HTTPException) as exc:
        await routes.assign_escalation(queue_id=at_second, agent_id=scene.profiles["agent_main"],
                                       current_user=scene.users["sup_pas"], db=scene.conn, _=None)
    assert exc.value.status_code == 409 and exc.value.error_code is ErrorCode.TARGET_AGENT_OUT_OF_SCOPE
    # nor is that agent, nor one without a site (assignments of every site),
    # readable by the secondary-site supervisor
    for agent in ("agent_main", "agent_pas2"):
        with pytest.raises(HTTPException) as exc:
            await routes.get_agent_assignments(agent_profile_id=scene.profiles[agent],
                                               current_user=scene.users["sup_site"], db=scene.conn, _=None)
        assert exc.value.status_code == 404, agent
    # yet the agent without a site may receive a file of the secondary site
    out = await routes.assign_escalation(queue_id=at_second, agent_id=scene.profiles["agent_pas2"],
                                         current_user=scene.users["sup_site"], db=scene.conn, _=None)
    assert out["assigned_to"] == scene.users["agent_pas2"].id
    at_second = await scene.escalated("at_second2", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas",
                                      location=second)
    assert (await _reject(scene, "sup_site", "at_second2"))["new_status"] == "REJECTED"


async def test_sla_expiry_does_not_free_the_escalator(scene):
    """sup_pas escalated 'own'; nobody decided in time, the SLA expiry clears
    escalated_by. sup_pas still may not take it over nor hand it to an agent
    of their choice; once another supervisor gives it back, they may decide."""
    from app.modules.service_requests.services import request_transitions as rt

    rid = scene.requests["own"]
    assert await rt.expire_escalation(scene.conn, rid, hours=72) is not None
    assert await scene.conn.fetchval("SELECT escalated_by FROM service_requests WHERE id = $1", rid) is None
    for target in ("sup_pas", "agent_pas2"):
        with pytest.raises(HTTPException) as exc:
            await routes.reassign_request(
                request_id=rid, body=routes.ReassignRequestBody(target_agent_id=scene.profiles[target]),
                current_user=scene.users["sup_pas"], db=scene.conn, _=None)
        assert exc.value.status_code == 403 and exc.value.error_code is ErrorCode.OWN_ESCALATION
    # an automatic move never hands it back to the escalator
    with pytest.raises(rt.TransitionError) as exc:
        await rt.assign(scene.conn, rid, target=await rt.resolve_agent(scene.conn, scene.profiles["sup_pas"]),
                        actor_user_id=None, method="auto", reason="workload_imbalance",
                        history_action="rebalanced")
    assert exc.value.code == "escalator_excluded"
    # another supervisor takes charge and gives it back: now they may decide
    await routes.reassign_request(
        request_id=rid, body=routes.ReassignRequestBody(target_agent_id=scene.profiles["sup_pas"]),
        current_user=scene.users["sup_parent"], db=scene.conn, _=None)
    out = await rt.decide(scene.conn, rid, actor_user_id=UUID(scene.users["sup_pas"].id), decision="reject",
                          as_supervisor=False, rejection_reason="documents forged")
    assert out.new_status == "REJECTED"


async def test_re_escalation_keeps_the_first_escalator_barred(scene):
    """sup_pas escalated 'own', it expired unhandled, agent_pas2 re-escalated:
    escalated_by is now agent_pas2, yet sup_pas still may not decide it."""
    from app.modules.service_requests.services import request_transitions as rt

    rid = scene.requests["own"]
    await rt.expire_escalation(scene.conn, rid, hours=72)
    await scene.conn.execute(
        """UPDATE service_requests SET escalated = true, escalated_at = NOW(), escalated_by = $2,
                  escalation_reason = 'still unclear' WHERE id = $1""", rid, UUID(scene.users["agent_pas2"].id))
    await scene.conn.execute(
        """INSERT INTO service_request_history (service_request_id, action, previous_status, new_status,
                                                performed_by, comment, performed_at)
           VALUES ($1, 'escalated', 'UNDER_REVIEW', 'UNDER_REVIEW', $2, 'still unclear',
                   NOW() + interval '1 hour')""",
        # later than the first escalation (same transaction: NOW() would tie)
        rid, UUID(scene.users["agent_pas2"].id))
    with pytest.raises(HTTPException) as exc:
        await _reject(scene, "sup_pas", "own")
    assert exc.value.status_code == 403 and exc.value.error_code is ErrorCode.OWN_ESCALATION
    assert (await _reject(scene, "sup_parent", "own"))["new_status"] == "REJECTED"


async def test_city_supervisor_without_a_site_gets_nothing(scene):
    """AYUNTAMIENTO is a city jurisdiction: a supervisor profile without a site
    sees no escalation, no agent, no balance (fail closed on every route)."""
    await scene.person("sup_city", entity="AYUNTAMIENTO", supervisor=True)
    await scene.person("agent_city", entity="AYUNTAMIENTO", location=await scene.site("AYUNTAMIENTO", True))
    await scene.person("agent_city_unsited", entity="AYUNTAMIENTO")
    await scene.escalated("city", "CONTRATO_OBRA", "AYUNTAMIENTO", by="agent_city",
                          location=await scene.site("AYUNTAMIENTO", True))
    assert await _listed(scene, "sup_city") == set()
    assert await routes.list_agents(include_unavailable=True, entity_location_id=None,
                                    current_user=scene.users["sup_city"], db=scene.conn, _=None) == []
    balance = await routes.get_workload_balance(current_user=scene.users["sup_city"], db=scene.conn, _=None)
    assert balance.report.total_agents == 0 and balance.agents == []
    with pytest.raises(HTTPException) as exc:
        await _reject(scene, "sup_city", "city")
    assert exc.value.status_code == 404


async def test_site_supervisor_lists_only_agents_of_the_site(scene):
    """DGT is a root entity: dispatch still sees its unsited agent at a site,
    but a supervisor held to that site does not list it (its workload spans
    every site), consistently with get_agent_assignments (404)."""
    second = await scene.site("DGT", False)
    await scene.person("sup_dgt_site", entity="DGT", supervisor=True, location=second)
    await scene.person("agent_dgt_site", entity="DGT", location=second)
    repo = get_workload_repository(scene.conn)
    dispatch = await repo.get_available_agents(scene.conn, max_workload_pct=100,
                                               entity_ids=[await scene.entity("DGT")], entity_location_id=second)
    assert scene.profiles["agent_dgt"] in {a.agent_profile_id for a in dispatch}
    for listed in (
        await routes.list_agents(include_unavailable=True, entity_location_id=None,
                                 current_user=scene.users["sup_dgt_site"], db=scene.conn, _=None),
        (await routes.get_workload_balance(current_user=scene.users["sup_dgt_site"], db=scene.conn, _=None)).agents,
    ):
        ids = {a.agent_profile_id for a in listed}
        assert scene.profiles["agent_dgt_site"] in ids
        assert scene.profiles["agent_dgt"] not in ids


async def test_site_supervisor_bulk_reassign_and_reports_stay_on_the_site(scene):
    main, second = await scene.site("CNEDOGE_PASAPORTE", True), await scene.site("CNEDOGE_PASAPORTE", False)
    await scene.person("sup_site", entity="CNEDOGE_PASAPORTE", supervisor=True, location=second)
    await scene.person("agent_main", entity="CNEDOGE_PASAPORTE", location=main)
    await scene.person("agent_second", entity="CNEDOGE_PASAPORTE", location=second)
    await scene.person("agent_second2", entity="CNEDOGE_PASAPORTE", location=second)
    for who in ("agent_main", "agent_second"):
        await scene.conn.execute(
            """INSERT INTO agent_workflow_proficiency (agent_profile_id, workflow_code, completions_total, success_rate)
               VALUES ($1, 'PASAPORTE_NUEVO', 9, 95)""", scene.profiles[who])
    page = await routes.get_proficiency_overview(page=1, page_size=50, current_user=scene.users["sup_site"],
                                                 db=scene.conn, _=None)
    listed = {str(i["agent_profile_id"]) for i in page.items}
    assert str(scene.profiles["agent_second"]) in listed and str(scene.profiles["agent_main"]) not in listed
    assert page.total == len(page.items)
    for view in (lambda u: routes.get_proficiency_overview(page=1, page_size=5, current_user=u, db=scene.conn, _=None),
                 lambda u: routes.get_skills_gap(current_user=u, db=scene.conn, _=None)):
        with pytest.raises(HTTPException) as exc:
            await view(scene.users["agent_pas"])
        assert exc.value.status_code == 403

    async def assignment(key, agent, location):
        rid = await scene.escalated(key, "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas",
                                    location=location)
        return await scene.conn.fetchval(
            """INSERT INTO assignments (item_id, item_type, agent_profile_id, status)
               VALUES ($1, 'service_request', $2, 'assigned') RETURNING id""", rid, scene.profiles[agent])

    other_site = await assignment("a_other", "agent_main", main)
    own_site = await assignment("a_own", "agent_second", second)
    # item_type is free text: a request of the other site labelled otherwise,
    # held by an agent of this site, is still refused (resolved by id)
    mislabelled = await assignment("a_mislabelled", "agent_second", main)
    await scene.conn.execute("UPDATE assignments SET item_type = 'PASAPORTE_NUEVO' WHERE id = $1", mislabelled)
    with pytest.raises(HTTPException) as exc:
        await routes.bulk_reassign(body=routes.BulkReassignRequest(
            assignment_ids=[mislabelled], target_agent_id=scene.profiles["agent_second2"]),
            current_user=scene.users["sup_site"], db=scene.conn, _=None)
    assert exc.value.status_code == 404
    bulk = routes.BulkReassignRequest
    with pytest.raises(HTTPException) as exc:            # an assignment of the other site
        await routes.bulk_reassign(body=bulk(assignment_ids=[own_site, other_site],
                                             target_agent_id=scene.profiles["agent_second2"]),
                                   current_user=scene.users["sup_site"], db=scene.conn, _=None)
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:            # a target of the other site
        await routes.bulk_reassign(body=bulk(assignment_ids=[own_site], target_agent_id=scene.profiles["agent_main"]),
                                   current_user=scene.users["sup_site"], db=scene.conn, _=None)
    assert exc.value.status_code == 404 and exc.value.error_code is ErrorCode.AGENT_NOT_FOUND


async def test_bulk_reassign_moves_a_mislabelled_request_through_the_transition_service(scene):
    """An assignment whose item is a service request goes through
    transitions.assign (queue, request and history kept together) whatever
    its item_type says."""
    rid = scene.requests["pas"]
    await scene.conn.execute(  # an ordinary (not escalated) request in progress
        """UPDATE service_requests SET escalated = false, escalated_at = NULL, escalated_by = NULL,
                  escalation_reason = NULL WHERE id = $1""", rid)
    aid = await scene.conn.fetchval(
        """INSERT INTO assignments (item_id, item_type, agent_profile_id, status)
           VALUES ($1, 'PASAPORTE_NUEVO', $2, 'assigned') RETURNING id""", rid, scene.profiles["agent_pas"])
    out = await routes.bulk_reassign(body=routes.BulkReassignRequest(
        assignment_ids=[aid], target_agent_id=scene.profiles["agent_pas2"]),
        current_user=scene.users["sup_pas"], db=scene.conn, _=None)
    assert out.reassigned == 1
    assert await scene.conn.fetchval("SELECT assigned_to FROM service_requests WHERE id = $1", rid) \
        == UUID(scene.users["agent_pas2"].id)
    assert await scene.conn.fetchval(
        "SELECT count(*) FROM service_request_history WHERE service_request_id = $1 AND action = 'bulk_reassigned'",
        rid) == 1
