# -*- coding: utf-8 -*-
"""Staff notifications against Postgres (P8-6c, migration 370).

Recipients of an escalation = the supervisors whose escalation list shows it
(compared with list_escalations on the seeded entity tree, sites included),
minus the escalator, minus those without queue.view. The producers write in
the transition's transaction; the API only ever touches the caller's rows.
Everything runs in the rolled-back transaction of the ``conn`` fixture.
"""

from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException

from app.modules.assignment.api import supervisor_routes as routes
from app.modules.service_requests.services import request_transitions as rt
from app.modules.staff_notifications import service as sn
from app.modules.staff_notifications.api import routes as api
from tests.integration.db.scope_scene import Scene

pytestmark = pytest.mark.asyncio

SUP_ROLE = "supervisor_dgt"  # any role holding queue.view; the scope comes from the profile


@pytest_asyncio.fixture
async def scene(conn):
    s = Scene(conn)
    pas_site = await s.site("CNEDOGE_PASAPORTE", main=False)
    ayto_main = await s.site("AYUNTAMIENTO", main=True)
    ayto_other = await s.site("AYUNTAMIENTO", main=False)
    for name, kw in {
        "sup_pas": dict(entity="CNEDOGE_PASAPORTE"),
        "sup_parent": dict(entity="CNEDOGE"),
        "sup_dgt": dict(entity="DGT"),
        "sup_min91": dict(ministry=91),
        "sup_pas_site": dict(entity="CNEDOGE_PASAPORTE", location=pas_site),   # held to its site
        "sup_ayto": dict(entity="AYUNTAMIENTO", location=ayto_main),           # city-scoped entity
        "sup_ayto_nosite": dict(entity="AYUNTAMIENTO"),                        # city-scoped, no site: nothing
    }.items():
        await s.person(name, supervisor=True, role_code=SUP_ROLE, **kw)
    await s.person("sup_pas_noperm", entity="CNEDOGE_PASAPORTE", supervisor=True)  # role without queue.view
    for name, entity in {"agent_pas": "CNEDOGE_PASAPORTE", "agent_pas2": "CNEDOGE_PASAPORTE",
                         "agent_dgt": "DGT", "agent_ayto": "AYUNTAMIENTO"}.items():
        await s.person(name, entity=entity)
    await s.escalated("pas", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas")
    await s.escalated("pas_site", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas", location=pas_site)
    await s.escalated("dgt", "CONDUCIR_NUEVO", "DGT", by="agent_dgt")
    await s.escalated("tesoro", "CONTRATO_OBRA", "TESORO", by="agent_dgt")
    # in the passport supervisors' scope by its workflow only (entity elsewhere)
    await s.escalated("wf_only", "PASAPORTE_NUEVO", "ONRC", by="agent_dgt")
    await s.escalated("ayto_main", "CONTRATO_OBRA", "AYUNTAMIENTO", by="agent_ayto", location=ayto_main)
    await s.escalated("ayto_other", "CONTRATO_OBRA", "AYUNTAMIENTO", by="agent_ayto", location=ayto_other)
    s.sites = {"pas_site": pas_site, "ayto_main": ayto_main}
    return s


async def _request(conn, rid):
    return await conn.fetchrow(
        "SELECT entity_code, workflow_code, entity_location_id, escalated_by FROM service_requests WHERE id = $1",
        rid)


async def _recipients(scene, key) -> set:
    r = await _request(scene.conn, scene.requests[key])
    got = await sn.escalation_recipients(scene.conn, entity_code=r["entity_code"],
                                         workflow_code=r["workflow_code"],
                                         location_id=r["entity_location_id"], escalated_by=r["escalated_by"])
    return {str(u) for u in got}


async def _listed_by(scene, who) -> set:
    out = await routes.list_escalations(status_filter=None, include_resolved=False, page=1, page_size=100,
                                        workflow_code=None, location_id=None, escalated_by=None, priority=None,
                                        min_age_hours=None, sla_state=None, search=None,
                                        current_user=scene.users[who], db=scene.conn, _=None)
    return {i.id for i in out.items}


def _ids(scene, *names) -> set:
    return {scene.users[n].id for n in names}


async def test_recipients_are_the_supervisors_whose_list_shows_the_escalation(scene):
    sups = ["sup_pas", "sup_parent", "sup_dgt", "sup_min91", "sup_pas_site", "sup_ayto", "sup_ayto_nosite"]
    listed = {who: await _listed_by(scene, who) for who in sups}
    for key, rid in scene.requests.items():
        expected = {scene.users[w].id for w in sups if rid in listed[w]}
        assert await _recipients(scene, key) & _ids(scene, *sups) == expected, key


async def test_site_rules(scene):
    assert await _recipients(scene, "pas") & _ids(scene, "sup_pas_site") == set()        # other site
    assert await _recipients(scene, "pas_site") >= _ids(scene, "sup_pas", "sup_pas_site", "sup_parent")
    assert await _recipients(scene, "ayto_main") >= _ids(scene, "sup_ayto")
    assert await _recipients(scene, "ayto_other") & _ids(scene, "sup_ayto") == set()
    for key in ("ayto_main", "ayto_other"):                                             # fail closed
        assert await _recipients(scene, key) & _ids(scene, "sup_ayto_nosite") == set()


async def test_a_shared_workflow_reaches_its_supervisors(scene):
    assert await _recipients(scene, "wf_only") >= _ids(scene, "sup_pas", "sup_parent")


async def test_permission_admin_and_escalator_are_excluded(scene, conn):
    got = await _recipients(scene, "pas")
    assert scene.users["sup_pas_noperm"].id not in got
    # a suspended account is not told
    await conn.execute("UPDATE users SET status = 'suspended' WHERE id = $1", UUID(scene.users["sup_pas"].id))
    assert scene.users["sup_pas"].id not in await _recipients(scene, "pas")
    await conn.execute("UPDATE users SET status = 'active' WHERE id = $1", UUID(scene.users["sup_pas"].id))
    # the escalator never notifies themself, even as a supervisor of the entity
    r = await _request(conn, scene.requests["pas"])
    own = await sn.escalation_recipients(conn, entity_code=r["entity_code"], workflow_code=r["workflow_code"],
                                         location_id=None, escalated_by=UUID(scene.users["sup_pas"].id))
    assert scene.users["sup_pas"].id not in {str(u) for u in own}
    # an admin account with a supervisor profile is not a recipient
    await conn.execute("UPDATE users SET role = 'admin' WHERE id = $1", UUID(scene.users["sup_parent"].id))
    assert scene.users["sup_parent"].id not in await _recipients(scene, "pas")


# ── producers ────────────────────────────────────────────────────────────────

async def _held(scene, name, workflow, entity, by):
    """A request under review held by agent ``by`` (queue assigned to them)."""
    rid = uuid4()
    citizen = await scene.person(f"cit-{name}", profile=False, role="citizen")
    uid = UUID(scene.users[by].id)
    await scene.conn.execute(
        """INSERT INTO service_requests (id, user_id, workflow_code, entity_code, status, payment_status,
                                         assigned_to, assigned_at, reference)
           VALUES ($1, $2, $3, $4, 'UNDER_REVIEW', 'completed', $5, NOW(), $6)""",
        rid, UUID(citizen.id), workflow, entity, uid, f"P86C-{scene.tag}-{name}")
    await scene.conn.execute(
        """INSERT INTO agent_work_queue (item_type, item_id, entity_code, declaration_type, priority_score,
                                         sla_deadline, status, assigned_to)
           VALUES ('service_request', $1, $2, $3, 0, NOW() + INTERVAL '2 days', 'assigned', $4)""",
        rid, entity, workflow, uid)
    scene.requests[name] = rid
    return rid


async def _notices(conn, rid, kind=None):
    rows = await conn.fetch(
        "SELECT user_id::text AS user_id, kind, payload FROM staff_notifications"
        " WHERE service_request_id = $1 AND ($2::text IS NULL OR kind = $2) ORDER BY user_id",
        rid, kind)
    return rows


async def test_escalation_notifies_the_supervisors_in_the_same_transaction(scene, conn):
    rid = await _held(scene, "h1", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas")
    await rt.escalate(conn, rid, agent_user_id=UUID(scene.users["agent_pas"].id),
                      reason="identity doubt", priority_boost=0)
    rows = await _notices(conn, rid, "escalation_created")
    assert {r["user_id"] for r in rows} == await _recipients(scene, "h1")
    assert _ids(scene, "sup_pas", "sup_parent") <= {r["user_id"] for r in rows}
    payload = rows[0]["payload"]
    assert '"reference": "P86C-' in payload and '"reason": "identity doubt"' in payload

    # a refused transition writes nothing (already escalated)
    before = len(await _notices(conn, rid))
    with pytest.raises(rt.TransitionError):
        await rt.escalate(conn, rid, agent_user_id=UUID(scene.users["agent_pas"].id),
                          reason="again", priority_boost=0)
    assert len(await _notices(conn, rid)) == before


async def test_supervisor_decision_notifies_the_escalator(scene, conn):
    rid = scene.requests["pas"]
    await rt.decide(conn, rid, actor_user_id=UUID(scene.users["sup_pas"].id), decision="reject",
                    as_supervisor=True, rejection_reason="forged document")
    rows = await _notices(conn, rid, "escalation_decided")
    assert [r["user_id"] for r in rows] == [scene.users["agent_pas"].id]
    assert '"decision": "reject"' in rows[0]["payload"]


async def test_assignment_notifies_the_target_not_the_actor(scene, conn):
    rid = await _held(scene, "h2", "PASAPORTE_NUEVO", "CNEDOGE_PASAPORTE", by="agent_pas")
    target = await rt.resolve_agent(conn, scene.profiles["agent_pas2"])
    await rt.assign(conn, rid, target=target, actor_user_id=UUID(scene.users["sup_pas"].id))
    rows = await _notices(conn, rid)
    assert [(r["user_id"], r["kind"]) for r in rows] == [(scene.users["agent_pas2"].id, "request_assigned")]

    # taking a file yourself is not a notice
    me = await rt.resolve_agent(conn, scene.profiles["sup_pas"])
    await rt.assign(conn, rid, target=me, actor_user_id=UUID(scene.users["sup_pas"].id))
    assert len(await _notices(conn, rid)) == 1


async def test_escalation_assigned_tells_target_and_escalator(scene, conn):
    rid = scene.requests["pas"]
    target = await rt.resolve_agent(conn, scene.profiles["agent_pas2"])
    await rt.assign(conn, rid, target=target, actor_user_id=UUID(scene.users["sup_pas"].id),
                    escalated=True, history_action="escalation_assigned")
    got = {(r["user_id"], r["kind"]) for r in await _notices(conn, rid)}
    assert got == {(scene.users["agent_pas2"].id, "request_assigned"),
                   (scene.users["agent_pas"].id, "escalation_decided")}


async def test_expiry_notifies_the_escalator(scene, conn):
    rid = scene.requests["dgt"]
    assert await rt.expire_escalation(conn, rid, hours=72) is not None
    rows = await _notices(conn, rid, "escalation_expired")
    assert [r["user_id"] for r in rows] == [scene.users["agent_dgt"].id]


# ── API and retention ────────────────────────────────────────────────────────

async def test_api_serves_and_marks_only_the_callers_rows(scene, conn):
    me = SimpleNamespace(id=scene.users["agent_pas"].id)
    other = SimpleNamespace(id=scene.users["agent_dgt"].id)
    a = await sn.notify(conn, [UUID(me.id)], "escalation_expired", request_id=scene.requests["pas"],
                        payload={"reference": "R-1", "hours": 72})
    # same transaction, same NOW(): age the first one so the order is observable
    await conn.execute("UPDATE staff_notifications SET created_at = created_at - INTERVAL '1 minute'"
                       " WHERE user_id = $1", UUID(me.id))
    await sn.notify(conn, [UUID(me.id), UUID(other.id)], "request_assigned", request_id=scene.requests["dgt"])
    assert a == 1

    page = await api.list_notifications(unread_only=False, limit=20, offset=0, current_user=me, db=conn)
    assert page["total"] == 2 and page["unread"] == 2
    assert page["items"][0]["kind"] == "request_assigned"            # newest first
    assert (await api.unread_count(current_user=me, db=conn))["count"] == 2

    theirs = (await api.list_notifications(unread_only=False, limit=20, offset=0, current_user=other,
                                           db=conn))["items"][0]["id"]
    with pytest.raises(HTTPException) as exc:
        await api.mark_read(theirs, current_user=me, db=conn)
    assert exc.value.status_code == 404
    assert (await api.unread_count(current_user=other, db=conn))["count"] == 1

    first = page["items"][0]["id"]
    await api.mark_read(first, current_user=me, db=conn)
    unread = await api.list_notifications(unread_only=True, limit=20, offset=0, current_user=me, db=conn)
    assert unread["total"] == 1 and unread["unread"] == 1
    assert (await api.mark_all_read(current_user=me, db=conn))["updated"] == 1
    assert (await api.unread_count(current_user=me, db=conn))["count"] == 0
    assert (await api.unread_count(current_user=other, db=conn))["count"] == 1


async def test_offset_past_the_end_still_reports_the_total(scene, conn):
    me = SimpleNamespace(id=scene.users["agent_pas"].id)
    await sn.notify(conn, [UUID(me.id)], "request_assigned", request_id=scene.requests["pas"])
    page = await api.list_notifications(unread_only=False, limit=20, offset=5, current_user=me, db=conn)
    assert page["items"] == [] and page["total"] == 1


async def test_unknown_kind_is_refused(conn):
    with pytest.raises(ValueError):
        await sn.notify(conn, [uuid4()], "anything", request_id=None)


async def test_retention(scene, conn):
    uid = UUID(scene.users["agent_pas"].id)
    for kind, created, read in [("request_assigned", "40 days", "35 days"),    # read > 30 d: purged
                                ("request_assigned", "40 days", None),         # unread, 40 d: kept
                                ("request_assigned", "10 days", "9 days"),     # read recently: kept
                                ("escalation_expired", "100 days", None)]:     # > 90 d: purged
        await conn.execute(
            """INSERT INTO staff_notifications (user_id, kind, created_at, read_at)
               VALUES ($1, $2, NOW() - $3::text::interval, NOW() - $4::text::interval)""",
            uid, kind, created, read)
    assert await sn.purge(conn) >= 2
    left = await conn.fetch("SELECT created_at, read_at FROM staff_notifications WHERE user_id = $1", uid)
    assert len(left) == 2
