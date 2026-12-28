# -*- coding: utf-8 -*-
"""Supervisor escalations list: server-side pagination, filters, SLA, facets (P8-6a).

Each test runs in the rolled-back transaction of the ``conn`` fixture.
"""

from datetime import timedelta
from uuid import UUID

import pytest
import pytest_asyncio

from app.modules.assignment.api import supervisor_routes as routes
from tests.integration.db.scope_scene import Scene

pytestmark = pytest.mark.asyncio

ENTITY, WF, WF2 = "CNEDOGE_PASAPORTE", "PASAPORTE_NUEVO", "PASAPORTE_RENOVACION"


@pytest_asyncio.fixture
async def scene(conn):
    s = Scene(conn)
    s.main = await s.site(ENTITY, True)
    s.second = await s.site(ENTITY, False)
    await s.person("sup", entity=ENTITY, supervisor=True)
    await s.person("ag1", entity=ENTITY)
    await s.person("ag2", entity=ENTITY)
    # fresh, 5h old (SLA warning), 30h old (overdue); two workflows, two sites, two escalators
    for name, wf, by, loc, hours in (("fresh", WF, "ag1", s.main, 0), ("warn", WF2, "ag2", s.second, 5),
                                     ("late", WF, "ag1", s.second, 30)):
        rid = await s.escalated(name, wf, ENTITY, by=by, location=loc)
        await conn.execute("UPDATE service_requests SET escalated_at = NOW() - make_interval(hours => $2),"
                           " priority = $3 WHERE id = $1", rid, hours, "URGENT" if name == "late" else "NORMAL")
    return s


async def _list(scene, **filters):
    args = dict(status_filter=None, include_resolved=False, page=1, page_size=50, workflow_code=None,
                location_id=None, escalated_by=None, priority=None, min_age_hours=None, sla_state=None, search=None)
    args.update(filters)
    return await routes.list_escalations(**args, current_user=scene.users["sup"], db=scene.conn, _=None)


def _mine(scene, out):
    names = {v: k for k, v in scene.requests.items()}
    return [names[i.id] for i in out.items if i.id in names]


async def test_page_carries_the_total_and_sla_state(scene):
    out = await _list(scene, page_size=2)
    assert out.total >= 3 and len(out.items) == 2 and out.page == 1
    full = {i.id: i for i in (await _list(scene)).items}
    late, warn, fresh = (full[scene.requests[n]] for n in ("late", "warn", "fresh"))
    assert (late.sla_state, warn.sla_state, fresh.sla_state) == ("overdue", "warning", "ok")
    assert late.age_hours >= 29.9
    assert late.expires_at - late.escalated_at == timedelta(hours=72)  # back to dispatch after 72h
    assert warn.location_id == scene.second and late.priority == "URGENT"
    assert late.escalated_by_id == UUID(scene.users["ag1"].id)
    past = await _list(scene, page=999)
    assert past.items == [] and past.total == out.total  # past the last page, the total stays right


@pytest.mark.parametrize("filters, expected", [
    ({"workflow_code": WF}, {"fresh", "late"}),
    ({"sla_state": "overdue"}, {"late"}),
    ({"sla_state": "warning"}, {"warn"}),
    ({"min_age_hours": 4}, {"warn", "late"}),
    ({"priority": "URGENT"}, {"late"}),
])
async def test_filters_apply_server_side(scene, filters, expected):
    assert set(_mine(scene, await _list(scene, **filters))) == expected


async def test_site_escalator_and_search_filters(scene):
    assert set(_mine(scene, await _list(scene, location_id=scene.second))) == {"warn", "late"}
    assert set(_mine(scene, await _list(scene, escalated_by=UUID(scene.users["ag2"].id)))) == {"warn"}
    ref = await scene.conn.fetchval("SELECT reference FROM service_requests WHERE id = $1", scene.requests["warn"])
    assert _mine(scene, await _list(scene, search=ref)) == ["warn"]
    # the reason and the escalating agent's name are searched too
    await scene.conn.execute("UPDATE service_requests SET escalation_reason = 'Sello ilegible en el anexo'"
                             " WHERE id = $1", scene.requests["late"])
    assert _mine(scene, await _list(scene, search="sello ILEGIBLE")) == ["late"]
    await scene.conn.execute("UPDATE users SET first_name = 'Zacarias', last_name = 'Obiang'"
                             " WHERE id = $1", UUID(scene.users["ag2"].id))
    assert _mine(scene, await _list(scene, search="zacarias obiang")) == ["warn"]


async def test_facets_offer_only_values_in_scope(scene):
    f = await routes.get_escalation_facets(status_filter=None, current_user=scene.users["sup"], db=scene.conn, _=None)
    wf = {x.value: x.count for x in f.workflows}
    assert wf.get(WF, 0) >= 2 and wf.get(WF2, 0) >= 1
    assert {str(scene.main), str(scene.second)} <= {x.value for x in f.sites}
    assert f.sla["overdue"] >= 1 and f.sla["warning"] >= 1 and f.priorities.get("URGENT", 0) >= 1
    # another entity's supervisor sees none of them
    await scene.person("sup_dgt", entity="DGT", supervisor=True)
    other = await routes.get_escalation_facets(status_filter=None, current_user=scene.users["sup_dgt"],
                                               db=scene.conn, _=None)
    assert not ({str(scene.main), str(scene.second)} & {x.value for x in other.sites})


class _RecordingPerms:
    """PermissionService stand-in granting only ``granted``; records what was asked."""

    def __init__(self, *granted):
        self.granted, self.asked = set(granted), []

    async def has_permission(self, user_id, permission, user=None):
        self.asked.append(permission)
        return permission in self.granted


async def test_dead_letters_total_beyond_the_cap_and_actions_per_permission(scene, monkeypatch):
    for name, wf in (("fresh", WF), ("warn", WF2)):
        await scene.conn.execute(
            """INSERT INTO assignment_outbox (service_request_id, workflow_code, entity_code, status, retry_count)
               VALUES ($1, $2, $3, 'dead_letter', 5)""", scene.requests[name], wf, ENTITY)
    monkeypatch.setattr(routes, "DEAD_LETTER_LIMIT", 1)
    perms = _RecordingPerms("agent.manage_workload")
    out = await routes.get_dead_letters(current_user=scene.users["sup"], db=scene.conn, _=None,
                                        permission_service=perms)
    assert len(out.items) == 1 and out.total == 2  # the list is capped, the total is not
    assert (out.can_retry, out.can_rebalance) == (False, True)
    assert set(perms.asked) == {"assignment.reassign", "agent.manage_workload"}
