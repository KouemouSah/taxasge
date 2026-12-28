# -*- coding: utf-8 -*-
"""/api/v1/assignments against Postgres (P8-4).

Before: the service dependency raised a TypeError (9 write routes answered
500), POST /auto never passed the connection, GET / returned every
assignment to accounts without an agent profile (citizen / company /
accountant roles held assignment.list), and the writes that did run bypassed
the transition service (request row, queue and history left behind;
reassign created no new assignment).

Each test runs in the rolled-back transaction of the ``conn`` fixture; the
dispatch outbox is a table, nothing leaves the database.
"""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from app.core.errors import ErrorCode
from app.modules.assignment.api import assignment_routes as AR
from app.modules.assignment.models.assignment_history import ReassignmentReason
from app.modules.service_requests.services import request_transitions as transitions
from tests.integration.db.scope_scene import Scene

pytestmark = pytest.mark.asyncio

WF = "CONTRATO_OBRA"  # in neither entity's workflow list: scope comes from the entity


@pytest_asyncio.fixture
async def scene(conn):
    s = Scene(conn)
    s.tesoro_main = await s.site("TESORO", main=True)
    s.tesoro_other = await s.site("TESORO", main=False)
    s.ayunt_site = await s.site("AYUNTAMIENTO", main=True)
    await s.person("sup_tesoro", entity="TESORO", supervisor=True, location=s.tesoro_main)
    await s.person("sup_site", entity="TESORO", supervisor=True, location=s.tesoro_other)
    await s.person("sup_ayunt", entity="AYUNTAMIENTO", supervisor=True, location=s.ayunt_site)
    await s.person("agent_tesoro", entity="TESORO", location=s.tesoro_main)
    await s.person("agent_tesoro_2", entity="TESORO", location=s.tesoro_main)
    await s.person("agent_tesoro_site", entity="TESORO", location=s.tesoro_other)
    await s.person("agent_ayunt", entity="AYUNTAMIENTO", location=s.ayunt_site)
    await s.person("admin", role="admin", role_code="admin", profile=False)
    await s.person("company", role="business", role_code="business", profile=False)
    return s


async def _request(s: Scene, name, entity="TESORO", location=None, status="UNDER_REVIEW", workflow=WF):
    rid = uuid4()
    citizen = await s.person(f"cit-{name}", profile=False, role="citizen")
    await s.conn.execute(
        """INSERT INTO service_requests (id, user_id, workflow_code, entity_code, status, payment_status,
                                         entity_location_id)
           VALUES ($1, $2, $3, $4, $5::service_request_status_enum, 'completed', $6)""",
        rid, UUID(citizen.id), workflow, entity, status, location if location else s.tesoro_main,
    )
    await s.conn.execute(
        """INSERT INTO agent_work_queue (item_type, item_id, entity_code, declaration_type, priority_score,
                                         sla_deadline, status)
           VALUES ('service_request', $1, $2, $3, 0, NOW() + INTERVAL '2 days', 'pending')""",
        rid, entity, workflow,
    )
    s.requests[name] = rid
    return rid


async def _assigned(s: Scene, name, agent, **kw) -> UUID:
    """A request held by ``agent``; returns the open assignment id."""
    rid = await _request(s, name, **kw)
    target = await transitions.resolve_agent(s.conn, s.profiles[agent])
    return await transitions.assign(s.conn, rid, target=target, actor_user_id=None, history_action="assigned")


def _call(route, **kw):
    return route.__wrapped__(permission_service=None, db=kw.pop("db"), **kw)


async def _list(s, who, **filters):
    args = dict(agent_profile_id=None, status_filter=None, item_id=None, item_type=None, limit=200, offset=0)
    args.update(filters)
    return await _call(AR.list_assignments, current_user=s.users[who], db=s.conn, **args)


async def _status(exc_info) -> int:
    return exc_info.value.status_code


# ─── reads ───────────────────────────────────────────────────────────────


async def test_list_refuses_accounts_without_agent_profile(scene):
    """The leak: a company account listed every assignment."""
    await _assigned(scene, "r1", "agent_tesoro")
    with pytest.raises(HTTPException) as exc:
        await _list(scene, "company")
    assert exc.value.error_code is ErrorCode.SUPERVISOR_REQUIRED


async def test_list_is_own_for_an_agent_and_scoped_for_a_supervisor(scene):
    a_main = await _assigned(scene, "main", "agent_tesoro")
    a_site = await _assigned(scene, "site", "agent_tesoro_site", location=scene.tesoro_other)
    a_ayunt = await _assigned(scene, "ayunt", "agent_ayunt", entity="AYUNTAMIENTO", location=scene.ayunt_site)
    mine = {a.id for a in await _list(scene, "agent_tesoro")}
    assert a_main in mine and a_site not in mine and a_ayunt not in mine
    # an agent cannot widen to another agent
    other = {a.id for a in await _list(scene, "agent_tesoro", agent_profile_id=scene.profiles["agent_tesoro_site"])}
    assert other <= mine
    tesoro = {a.id for a in await _list(scene, "sup_tesoro")}
    assert {a_main, a_site} <= tesoro and a_ayunt not in tesoro
    site = {a.id for a in await _list(scene, "sup_site")}
    assert a_site in site and a_main not in site
    everything = {a.id for a in await _list(scene, "admin")}
    assert {a_main, a_site, a_ayunt} <= everything


async def test_get_is_the_assignee_or_a_supervisor_of_entity_and_site(scene):
    aid = await _assigned(scene, "g", "agent_tesoro")
    get = AR.get_assignment.__wrapped__
    assert (await get(assignment_id=aid, current_user=scene.users["agent_tesoro"],
                      permission_service=None, db=scene.conn)).id == aid
    assert (await get(assignment_id=aid, current_user=scene.users["sup_tesoro"],
                      permission_service=None, db=scene.conn)).id == aid
    with pytest.raises(HTTPException) as exc:
        await get(assignment_id=aid, current_user=scene.users["agent_tesoro_2"],
                  permission_service=None, db=scene.conn)
    assert exc.value.error_code is ErrorCode.SUPERVISOR_REQUIRED
    for who in ("sup_ayunt", "sup_site"):
        with pytest.raises(HTTPException) as exc:
            await get(assignment_id=aid, current_user=scene.users[who], permission_service=None, db=scene.conn)
        assert exc.value.status_code == 404, who


async def test_assignable_items_follow_entity_site_and_assignable_statuses(scene):
    main = await _request(scene, "main")
    site = await _request(scene, "site", location=scene.tesoro_other)
    # IN_PROGRESS was listed by the old query but transitions.assign refuses it
    approved = await _request(scene, "done", status="IN_PROGRESS")

    async def ids(who):
        res = await _call(AR.get_assignable_items, current_user=scene.users[who], db=scene.conn,
                          tab="unassigned", entity_code=None, entity_location_id=None, search=None,
                          page=1, page_size=100)
        return {UUID(i["id"]) for i in res["items"]}

    tesoro = await ids("sup_tesoro")
    assert {main, site} <= tesoro and approved not in tesoro
    assert (await ids("sup_site")) & {main, site} == {site}
    assert not (await ids("sup_ayunt")) & {main, site}


async def test_available_agents_follow_entity_and_site(scene):
    async def agents(who, code="TESORO"):
        res = await _call(AR.get_available_agents_for_item, current_user=scene.users[who], db=scene.conn,
                          entity_code=code)
        return {UUID(a["agent_profile_id"]) for a in res["agents"]}

    assert scene.profiles["agent_tesoro"] in await agents("sup_tesoro")
    site = await agents("sup_site")
    assert scene.profiles["agent_tesoro_site"] in site and scene.profiles["agent_tesoro"] not in site
    with pytest.raises(HTTPException) as exc:
        await agents("sup_ayunt")
    assert exc.value.status_code == 404


async def test_public_roles_hold_no_assignment_permission(conn):
    """Migration 367."""
    held = await conn.fetch(
        """SELECT r.code, p.name FROM role_permissions rp JOIN roles r ON r.id = rp.role_id
           JOIN permissions p ON p.id = rp.permission_id
           WHERE r.code IN ('citizen', 'business', 'accountant') AND p.name LIKE 'assignment.%'""")
    assert held == []


# ─── writes through the transition service ──────────────────────────────


async def _sr(scene, rid):
    return await scene.conn.fetchrow("SELECT assigned_to, escalated FROM service_requests WHERE id = $1", rid)


async def test_manual_assignment_goes_through_the_transition_service(scene):
    rid = await _request(scene, "m")
    body = AR.ManualAssignmentRequest(item_id=rid, agent_profile_id=scene.profiles["agent_tesoro"], notes="go")
    created = await _call(AR.create_manual_assignment, request=body, current_user=scene.users["sup_tesoro"],
                          db=scene.conn)
    assert created.item_id == rid and created.agent_profile_id == scene.profiles["agent_tesoro"]
    assert (await _sr(scene, rid))["assigned_to"] == UUID(scene.users["agent_tesoro"].id)
    assert await scene.conn.fetchval(
        "SELECT status FROM agent_work_queue WHERE item_id = $1", rid) == "assigned"
    assert await scene.conn.fetchval(
        "SELECT count(*) FROM service_request_history WHERE service_request_id = $1 AND action = 'assigned'",
        rid) == 1


async def test_manual_assignment_refuses_out_of_scope_items_and_targets(scene):
    ayunt = await _request(scene, "a", entity="AYUNTAMIENTO", location=scene.ayunt_site)
    rid = await _request(scene, "t")
    sup = scene.users["sup_tesoro"]
    with pytest.raises(HTTPException) as exc:
        await _call(AR.create_manual_assignment, current_user=sup, db=scene.conn,
                    request=AR.ManualAssignmentRequest(item_id=ayunt, agent_profile_id=scene.profiles["agent_tesoro"]))
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await _call(AR.create_manual_assignment, current_user=sup, db=scene.conn,
                    request=AR.ManualAssignmentRequest(item_id=rid, agent_profile_id=scene.profiles["agent_ayunt"]))
    assert exc.value.error_code is ErrorCode.AGENT_NOT_FOUND
    with pytest.raises(HTTPException) as exc:  # unknown item (an obligation, a typo)
        await _call(AR.create_manual_assignment, current_user=sup, db=scene.conn,
                    request=AR.ManualAssignmentRequest(item_id=uuid4(), agent_profile_id=scene.profiles["agent_tesoro"]))
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException) as exc:  # a plain agent
        await _call(AR.create_manual_assignment, current_user=scene.users["agent_tesoro"], db=scene.conn,
                    request=AR.ManualAssignmentRequest(item_id=rid, agent_profile_id=scene.profiles["agent_tesoro"]))
    assert exc.value.error_code is ErrorCode.SUPERVISOR_REQUIRED


async def test_reassign_opens_a_new_assignment_for_the_new_agent(scene):
    old = await _assigned(scene, "r", "agent_tesoro")
    rid = scene.requests["r"]
    new = await _call(AR.reassign_assignment, assignment_id=old, current_user=scene.users["sup_tesoro"],
                      db=scene.conn,
                      request=AR.ReassignmentRequest(new_agent_profile_id=scene.profiles["agent_tesoro_2"],
                                                     reason=ReassignmentReason.WORKLOAD_IMBALANCE))
    assert new.id != old and new.agent_profile_id == scene.profiles["agent_tesoro_2"]
    closed = await scene.conn.fetchrow(
        "SELECT status::text AS status, reassignment_reason::text AS reason FROM assignments WHERE id = $1", old)
    assert dict(closed) == {"status": "reassigned", "reason": "workload_imbalance"}
    assert (await _sr(scene, rid))["assigned_to"] == UUID(scene.users["agent_tesoro_2"].id)


async def test_reassign_refuses_a_target_outside_the_scope(scene):
    old = await _assigned(scene, "x", "agent_tesoro")
    with pytest.raises(HTTPException) as exc:
        await _call(AR.reassign_assignment, assignment_id=old, current_user=scene.users["sup_tesoro"],
                    db=scene.conn,
                    request=AR.ReassignmentRequest(new_agent_profile_id=scene.profiles["agent_ayunt"],
                                                   reason=ReassignmentReason.SUPERVISOR_DECISION))
    assert exc.value.status_code in (403, 404)


async def test_cancel_sends_the_request_back_to_dispatch(scene):
    aid = await _assigned(scene, "c", "agent_tesoro")
    rid = scene.requests["c"]
    await _call(AR.cancel_assignment, assignment_id=aid, current_user=scene.users["sup_tesoro"], db=scene.conn)
    assert (await _sr(scene, rid))["assigned_to"] is None
    assert await scene.conn.fetchval("SELECT status::text FROM assignments WHERE id = $1", aid) == "cancelled"
    assert await scene.conn.fetchval("SELECT status FROM agent_work_queue WHERE item_id = $1", rid) == "pending"
    assert await scene.conn.fetchval(
        "SELECT count(*) FROM assignment_outbox WHERE service_request_id = $1", rid) == 1
    assert await scene.conn.fetchval(
        "SELECT count(*) FROM service_request_history WHERE service_request_id = $1 AND action = 'unassigned'",
        rid) == 1
    with pytest.raises(HTTPException) as exc:  # already closed
        await _call(AR.cancel_assignment, assignment_id=aid, current_user=scene.users["sup_tesoro"], db=scene.conn)
    assert exc.value.status_code == 409


async def test_cancel_is_scoped_to_entity_and_site(scene):
    aid = await _assigned(scene, "cs", "agent_tesoro")
    for who in ("sup_ayunt", "sup_site"):
        with pytest.raises(HTTPException) as exc:
            await _call(AR.cancel_assignment, assignment_id=aid, current_user=scene.users[who], db=scene.conn)
        assert exc.value.status_code == 404, who


async def test_metadata_changes_only_on_open_assignments_of_the_scope(scene):
    aid = await _assigned(scene, "meta", "agent_tesoro")
    sup = scene.users["sup_tesoro"]
    upd = await _call(AR.update_priority, assignment_id=aid, current_user=sup, db=scene.conn,
                      request=AR.UpdatePriorityRequest(priority_level=9))
    assert upd.priority_level == 9
    before = upd.deadline
    upd = await _call(AR.extend_deadline, assignment_id=aid, current_user=sup, db=scene.conn,
                      request=AR.ExtendDeadlineRequest(additional_days=3))
    assert upd.deadline is not None and (before is None or upd.deadline > before)
    upd = await _call(AR.update_notes, assignment_id=aid, current_user=sup, db=scene.conn,
                      request=AR.UpdateNotesRequest(notes="check the stamp"))
    assert upd.notes == "check the stamp"
    with pytest.raises(HTTPException) as exc:
        await _call(AR.update_notes, assignment_id=aid, current_user=scene.users["sup_ayunt"], db=scene.conn,
                    request=AR.UpdateNotesRequest(notes="x"))
    assert exc.value.status_code == 404
    await _call(AR.cancel_assignment, assignment_id=aid, current_user=sup, db=scene.conn)
    with pytest.raises(HTTPException) as exc:
        await _call(AR.update_priority, assignment_id=aid, current_user=sup, db=scene.conn,
                    request=AR.UpdatePriorityRequest(priority_level=2))
    assert exc.value.status_code == 409


async def test_auto_assignment_dispatches_within_the_scope(scene):
    rid = await _request(scene, "auto")
    with pytest.raises(HTTPException) as exc:
        await _call(AR.create_auto_assignment, current_user=scene.users["sup_ayunt"], db=scene.conn,
                    request=AR.AutoAssignmentRequest(item_id=rid))
    assert exc.value.status_code == 404
    created = await _call(AR.create_auto_assignment, current_user=scene.users["sup_tesoro"], db=scene.conn,
                          request=AR.AutoAssignmentRequest(item_id=rid))
    assert created.item_id == rid
    assert (await _sr(scene, rid))["assigned_to"] is not None
    with pytest.raises(HTTPException) as exc:  # already held: nothing to dispatch
        await _call(AR.create_auto_assignment, current_user=scene.users["sup_tesoro"], db=scene.conn,
                    request=AR.AutoAssignmentRequest(item_id=rid))
    assert exc.value.status_code == 409


class _Perms:
    def __init__(self, granted):
        self.granted, self.asked = granted, []

    async def has_permission(self, user_id, name, user=None):
        self.asked.append(name)
        return self.granted


async def test_reassigning_work_in_progress_needs_the_critical_permission(scene):
    aid = await _assigned(scene, "ip", "agent_tesoro")
    await scene.conn.execute("UPDATE assignments SET status = 'in_progress' WHERE id = $1", aid)
    body = AR.ReassignmentRequest(new_agent_profile_id=scene.profiles["agent_tesoro_2"],
                                  reason=ReassignmentReason.SUPERVISOR_DECISION)
    denied = _Perms(False)
    with pytest.raises(HTTPException) as exc:
        await AR.reassign_assignment.__wrapped__(assignment_id=aid, request=body, permission_service=denied,
                                                 current_user=scene.users["sup_tesoro"], db=scene.conn)
    assert exc.value.status_code == 403 and denied.asked == ["assignment.reassign_in_progress"]
    new = await AR.reassign_assignment.__wrapped__(assignment_id=aid, request=body, permission_service=_Perms(True),
                                                   current_user=scene.users["sup_tesoro"], db=scene.conn)
    assert new.agent_profile_id == scene.profiles["agent_tesoro_2"]


async def test_manual_assignment_applies_the_chosen_priority(scene):
    """The supervisor screen sends a priority: it used to be dropped silently."""
    rid = await _request(scene, "prio")
    body = AR.ManualAssignmentRequest(item_id=rid, agent_profile_id=scene.profiles["agent_tesoro"], priority_level=9)
    created = await _call(AR.create_manual_assignment, request=body, current_user=scene.users["sup_tesoro"],
                          db=scene.conn)
    assert created.priority_level == 9
    with pytest.raises(Exception):
        AR.ManualAssignmentRequest(item_id=rid, agent_profile_id=scene.profiles["agent_tesoro"], priority_level=11)


async def test_reassign_page_agent_list_is_the_supervision_scope(scene):
    """The admin reassign page lists /supervisor/agents: scoped to entity and site."""
    from app.modules.assignment.api import supervisor_routes as SR

    async def listed(who):
        rows = await SR.list_agents(include_unavailable=True, entity_location_id=None,
                                    current_user=scene.users[who], db=scene.conn, _=None)
        return {r.agent_profile_id for r in rows}

    site = await listed("sup_site")
    assert scene.profiles["agent_tesoro_site"] in site
    assert not site & {scene.profiles["agent_tesoro"], scene.profiles["agent_ayunt"]}
    assert scene.profiles["agent_ayunt"] not in await listed("sup_tesoro")


async def _eligible(scene, who, aid):
    rows = await AR.get_eligible_agents.__wrapped__(assignment_id=aid, current_user=scene.users[who],
                                                    permission_service=None, db=scene.conn)
    return [r.agent_profile_id for r in rows]


async def test_eligible_agents_are_exactly_the_competent_targets(scene):
    """The reassign page offered every agent of the scope; now the same rule as
    the write: competent for the request (entity/workflow), compatible site,
    not the current assignee."""
    aid = await _assigned(scene, "el", "agent_tesoro")  # request on the TESORO main site
    admin = await _eligible(scene, "admin", aid)
    assert scene.profiles["agent_tesoro_2"] in admin
    assert scene.profiles["agent_tesoro"] not in admin          # current assignee
    assert scene.profiles["agent_tesoro_site"] not in admin     # bound to another site
    assert scene.profiles["agent_ayunt"] not in admin           # cannot open a TESORO file
    # every agent offered is accepted by the write (the list never lies)
    for profile in admin:
        target = await transitions.resolve_agent(scene.conn, profile)
        assert await _handles_el(scene, target)
    new = await _call(AR.reassign_assignment, assignment_id=aid, current_user=scene.users["admin"], db=scene.conn,
                      request=AR.ReassignmentRequest(new_agent_profile_id=admin[0],
                                                     reason=ReassignmentReason.SUPERVISOR_DECISION))
    assert new.agent_profile_id == admin[0]


async def _handles_el(scene, target):
    from app.modules.assignment.api.supervisor_routes import target_handles_request
    return await target_handles_request(scene.conn, target, scene.requests["el"])


async def test_eligible_agents_follow_the_supervision_scope_and_open_status(scene):
    aid = await _assigned(scene, "es", "agent_tesoro")
    sup = await _eligible(scene, "sup_tesoro", aid)
    assert scene.profiles["agent_tesoro_2"] in sup and scene.profiles["agent_ayunt"] not in sup
    for who in ("sup_ayunt", "sup_site"):
        with pytest.raises(HTTPException) as exc:
            await _eligible(scene, who, aid)
        assert exc.value.status_code == 404, who
    with pytest.raises(HTTPException) as exc:
        await _eligible(scene, "agent_tesoro_2", aid)
    assert exc.value.error_code is ErrorCode.SUPERVISOR_REQUIRED
    await _call(AR.cancel_assignment, assignment_id=aid, current_user=scene.users["sup_tesoro"], db=scene.conn)
    with pytest.raises(HTTPException) as exc:
        await _eligible(scene, "sup_tesoro", aid)
    assert exc.value.status_code == 409


async def test_eligible_agents_never_leave_the_supervisors_entities(scene):
    """An agent of another entity may be competent through the workflow (here
    AYUNTAMIENTO is given the request's workflow, rolled back with the test):
    the admin is offered them, a TESORO supervisor is not (they could not
    assign them either)."""
    await scene.conn.execute(
        """UPDATE entities SET workflow_codes = COALESCE(workflow_codes, '[]'::jsonb) || to_jsonb($1::text)
           WHERE code = 'AYUNTAMIENTO'""", WF)
    await scene.person("agent_ayunt_nosite", entity="AYUNTAMIENTO")
    aid = await _assigned(scene, "bp", "agent_tesoro")
    outsider = scene.profiles["agent_ayunt_nosite"]
    assert outsider in await _eligible(scene, "admin", aid)
    assert outsider not in await _eligible(scene, "sup_tesoro", aid)
