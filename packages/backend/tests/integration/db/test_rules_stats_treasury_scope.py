# -*- coding: utf-8 -*-
"""Scope of assignment rules, agent statistics and the treasury context
against Postgres (P8-3b), in the rolled-back transaction of ``conn``.

Actors: TESORO supervisors (main office, secondary site, no site), an
AYUNTAMIENTO supervisor, a TESORO agent, an admin and accounts without agent
profile. Everything goes through the real route functions and SQL.
"""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from pydantic import ValidationError

from app.core.agent_scope import NO_ENTITY, NO_SITE
from app.core.errors import ErrorCode
from app.modules.assignment.api import statistics_routes as stats
from app.modules.assignment.api import supervisor_routes as routes
from app.modules.assignment.models.assignment_rule import AssignmentRuleCreate, AssignmentRuleUpdate, RuleStatus
from app.modules.assignment.repositories.rules_repository import RulesRepository
from app.modules.assignment.services.rules_engine import RulesEngine
from app.modules.service_requests.api import admin_routes as treasury
from tests.integration.db.scope_scene import Scene

pytestmark = pytest.mark.asyncio

ACTIONS = {"selection_strategy": "load_balance"}


@pytest_asyncio.fixture
async def scene(conn):
    s = Scene(conn)
    s.tesoro_main = await s.site("TESORO", main=True)
    s.tesoro_other = await s.site("TESORO", main=False)
    s.ayunt_site = await s.site("AYUNTAMIENTO", main=True)
    await s.person("sup_tesoro", entity="TESORO", supervisor=True, location=s.tesoro_main)
    await s.person("sup_site", entity="TESORO", supervisor=True, location=s.tesoro_other)
    await s.person("sup_nosite", entity="TESORO", supervisor=True)
    await s.person("sup_ayunt", entity="AYUNTAMIENTO", supervisor=True, location=s.ayunt_site)
    await s.person("agent_tesoro", entity="TESORO", location=s.tesoro_main)
    await s.person("agent_tesoro_site", entity="TESORO", location=s.tesoro_other)
    await s.person("agent_ayunt", entity="AYUNTAMIENTO", location=s.ayunt_site)
    await s.person("admin", role="admin", role_code="admin", profile=False)
    await s.person("no_profile", profile=False)
    return s


async def _create(scene, who, **fields):
    data = AssignmentRuleCreate(name=fields.pop("name", f"r-{uuid4().hex[:6]}"),
                                actions=fields.pop("actions", ACTIONS), **fields)
    return await routes.create_rule(rule_data=data, current_user=scene.users[who], db=scene.conn, _=None)


async def _raises(code, coro):
    with pytest.raises(HTTPException) as exc:
        await coro
    assert exc.value.error_code is code, exc.value.detail
    return exc.value


# ─── schema (migration 366) ───────────────────────────────────────────────


async def test_rules_accept_json_objects_and_refuse_empty_actions(scene):
    """The baseline checks called jsonb_array_length() on objects: no rule
    could be inserted at all."""
    created_by = UUID(scene.users["admin"].id)
    await scene.conn.execute(
        """INSERT INTO assignment_rules (name, entity_type, entity_id, conditions, actions, created_by)
           VALUES ('ok', 'treasury', 'TESORO', '{}'::jsonb, '{"selection_strategy": "round_robin"}'::jsonb, $1)""",
        created_by)
    for conditions, actions in (("[]", '{"a": 1}'), ("{}", "{}"), ("{}", '["x"]')):
        with pytest.raises(Exception, match="valid_(conditions|actions)"):
            async with scene.conn.transaction():
                await scene.conn.execute(
                    """INSERT INTO assignment_rules (name, entity_type, conditions, actions, created_by)
                       VALUES ('bad', 'global', $1::jsonb, $2::jsonb, $3)""", conditions, actions, created_by)
    with pytest.raises(ValidationError):
        AssignmentRuleCreate(name="x", entity_id="TESORO", actions={})


# ─── rules: ownership on create ──────────────────────────────────────────


async def test_supervisor_creates_a_rule_of_their_entity_with_the_real_type(scene):
    rule = await _create(scene, "sup_tesoro", entity_id="TESORO", entity_type="ministry",
                         conditions={"item_types": ["CONTRATO_OBRA"]})
    # the client's entity_type is ignored: the entity's own type is stored
    assert (rule.entity_id, rule.entity_type, rule.status) == ("TESORO", "treasury", RuleStatus.DRAFT)


async def test_create_refuses_foreign_unknown_and_global_rules(scene):
    await _raises(ErrorCode.RULE_ENTITY_FORBIDDEN, _create(scene, "sup_tesoro", entity_id="AYUNTAMIENTO"))
    await _raises(ErrorCode.RULE_ENTITY_UNKNOWN, _create(scene, "sup_tesoro", entity_id="NOPE_ENTITY"))
    await _raises(ErrorCode.RULE_ENTITY_FORBIDDEN, _create(scene, "sup_tesoro", entity_id=None))
    exc = await _raises(ErrorCode.SUPERVISOR_REQUIRED, _create(scene, "agent_tesoro", entity_id="TESORO"))
    assert exc.status_code == 403
    await _raises(ErrorCode.SUPERVISOR_REQUIRED, _create(scene, "no_profile", entity_id="TESORO"))
    glob = await _create(scene, "admin", entity_id=None)
    assert (glob.entity_id, glob.entity_type) == (None, "global")


async def test_a_site_named_in_the_conditions_belongs_to_the_rule_entity(scene):
    await _raises(ErrorCode.RULE_SITE_INVALID, _create(
        scene, "sup_tesoro", entity_id="TESORO", conditions={"entity_location_id": str(scene.ayunt_site)}))
    with pytest.raises(ValidationError):  # refused by the request model (422)
        await _create(scene, "sup_tesoro", entity_id="TESORO", conditions={"entity_location_id": "not-a-uuid"})
    rule = await _create(scene, "sup_tesoro", entity_id="TESORO",
                         conditions={"entity_location_id": str(scene.tesoro_other)})
    assert rule.conditions["entity_location_id"] == str(scene.tesoro_other)


async def test_site_supervisor_rules_are_pinned_to_their_site(scene):
    rule = await _create(scene, "sup_site", entity_id="TESORO")
    assert rule.conditions == {"entity_location_id": str(scene.tesoro_other)}
    await _raises(ErrorCode.RULE_SITE_ONLY, _create(
        scene, "sup_site", entity_id="TESORO", conditions={"entity_location_id": str(scene.tesoro_main)}))
    # an entity-wide rule steers every site: readable, not writable from a site
    wide = await _create(scene, "sup_nosite", entity_id="TESORO")
    assert (await routes.get_rule(rule_id=wide.id, current_user=scene.users["sup_site"], db=scene.conn, _=None)).id == wide.id
    await _raises(ErrorCode.RULE_SITE_ONLY, routes.activate_rule(
        rule_id=wide.id, current_user=scene.users["sup_site"], db=scene.conn, _=None))
    # and their own site rule: an update cannot move it to another site
    await _raises(ErrorCode.RULE_SITE_ONLY, routes.update_rule(
        rule_id=rule.id, update_data=AssignmentRuleUpdate(conditions={"entity_location_id": str(scene.tesoro_main)}),
        current_user=scene.users["sup_site"], db=scene.conn, _=None))


# ─── rules: by id ────────────────────────────────────────────────────────


async def test_rules_of_another_entity_are_not_found(scene):
    foreign = await _create(scene, "sup_ayunt", entity_id="AYUNTAMIENTO")
    sup = scene.users["sup_tesoro"]
    for call in (
        routes.get_rule(rule_id=foreign.id, current_user=sup, db=scene.conn, _=None),
        routes.update_rule(rule_id=foreign.id, update_data=AssignmentRuleUpdate(priority=99),
                           current_user=sup, db=scene.conn, _=None),
        routes.activate_rule(rule_id=foreign.id, current_user=sup, db=scene.conn, _=None),
        routes.deactivate_rule(rule_id=foreign.id, current_user=sup, db=scene.conn, _=None),
        routes.archive_rule(rule_id=foreign.id, current_user=sup, db=scene.conn, _=None),
    ):
        exc = await _raises(ErrorCode.RULE_NOT_FOUND, call)
        assert exc.status_code == 404
    status = await scene.conn.fetchval("SELECT status::text FROM assignment_rules WHERE id = $1", foreign.id)
    assert status == "draft"


async def test_update_cannot_move_a_rule_out_of_scope(scene):
    rule = await _create(scene, "sup_tesoro", entity_id="TESORO")
    await _raises(ErrorCode.RULE_ENTITY_FORBIDDEN, routes.update_rule(
        rule_id=rule.id, update_data=AssignmentRuleUpdate(entity_id="AYUNTAMIENTO", entity_type="entity"),
        current_user=scene.users["sup_tesoro"], db=scene.conn, _=None))
    updated = await routes.update_rule(
        rule_id=rule.id, update_data=AssignmentRuleUpdate(priority=80, entity_type="ministry"),
        current_user=scene.users["sup_tesoro"], db=scene.conn, _=None)
    assert (updated.priority, updated.entity_id, updated.entity_type) == (80, "TESORO", "treasury")


async def test_global_rules_are_read_only_for_supervisors(scene):
    glob = await _create(scene, "admin", entity_id=None)
    sup = scene.users["sup_tesoro"]
    assert (await routes.get_rule(rule_id=glob.id, current_user=sup, db=scene.conn, _=None)).id == glob.id
    await _raises(ErrorCode.RULE_ENTITY_FORBIDDEN, routes.archive_rule(
        rule_id=glob.id, current_user=sup, db=scene.conn, _=None))


async def test_status_transitions_are_guarded(scene):
    rule = await _create(scene, "sup_tesoro", entity_id="TESORO")
    sup = scene.users["sup_tesoro"]
    await _raises(ErrorCode.RULE_STATUS_CONFLICT, routes.deactivate_rule(
        rule_id=rule.id, current_user=sup, db=scene.conn, _=None))            # draft is not active
    assert (await routes.activate_rule(rule_id=rule.id, current_user=sup, db=scene.conn, _=None)).status == RuleStatus.ACTIVE
    await _raises(ErrorCode.RULE_STATUS_CONFLICT, routes.update_rule(
        rule_id=rule.id, update_data=AssignmentRuleUpdate(status=RuleStatus.ARCHIVED),
        current_user=sup, db=scene.conn, _=None))                              # archiving is DELETE
    await routes.archive_rule(rule_id=rule.id, current_user=sup, db=scene.conn, _=None)
    for call in (routes.activate_rule(rule_id=rule.id, current_user=sup, db=scene.conn, _=None),
                 routes.update_rule(rule_id=rule.id, update_data=AssignmentRuleUpdate(priority=5),
                                    current_user=sup, db=scene.conn, _=None)):
        exc = await _raises(ErrorCode.RULE_STATUS_CONFLICT, call)
        assert exc.status_code == 409


# ─── rules: lists and the dispatcher ─────────────────────────────────────


async def test_lists_show_own_and_global_rules_only(scene):
    mine = await _create(scene, "sup_tesoro", entity_id="TESORO")
    foreign = await _create(scene, "sup_ayunt", entity_id="AYUNTAMIENTO")
    glob = await _create(scene, "admin", entity_id=None)
    ids = {mine.id, foreign.id, glob.id}

    async def listed(who):
        page = await routes.list_rules(status_filter=None, page=1, page_size=100,
                                       current_user=scene.users[who], db=scene.conn, _=None)
        return {r.id for r in page.items} & ids

    assert await listed("sup_tesoro") == {mine.id, glob.id}
    assert await listed("sup_ayunt") == {foreign.id, glob.id}
    assert await listed("no_profile") == {glob.id}
    assert await listed("admin") == ids

    await scene.conn.execute(
        "UPDATE assignment_rules SET status = 'active', times_applied = 50 WHERE id = ANY($1::uuid[])", list(ids))
    report = await routes.get_rules_effectiveness(min_applications=10, current_user=scene.users["sup_tesoro"],
                                                  db=scene.conn, _=None)
    assert {r.rule_id for r in report} & ids == {mine.id, glob.id}


async def test_dispatcher_loads_only_the_file_entity_rules(scene):
    mine = await _create(scene, "sup_tesoro", entity_id="TESORO")
    foreign = await _create(scene, "sup_ayunt", entity_id="AYUNTAMIENTO")
    glob = await _create(scene, "admin", entity_id=None)
    await scene.conn.execute(
        "UPDATE assignment_rules SET status = 'active' WHERE id = ANY($1::uuid[])", [mine.id, foreign.id, glob.id])
    repo = RulesRepository()
    ours = {r.id for r in await repo.get_active_rules(scene.conn, entity_code="TESORO")}
    assert {mine.id, glob.id} <= ours and foreign.id not in ours
    none = {r.id for r in await repo.get_active_rules(scene.conn)}
    assert glob.id in none and not {mine.id, foreign.id} & none


async def test_workflow_rules_match_service_requests(scene):
    rule = await _create(scene, "sup_tesoro", entity_id="TESORO", conditions={"item_types": ["CONTRATO_OBRA"]})
    engine = RulesEngine(RulesRepository())
    hit = engine._evaluate_rule(rule, "service_request", {"workflow_code": "CONTRATO_OBRA"})
    miss = engine._evaluate_rule(rule, "service_request", {"workflow_code": "LICENCIA_X"})
    assert hit.matched and not miss.matched


# ─── agent statistics ────────────────────────────────────────────────────


async def _agent_stats(scene, who, target):
    return await stats.get_agent_statistics(agent_profile_id=scene.profiles[target], period_days=30,
                                            current_user=scene.users[who], db=scene.conn, _=None)


async def test_agent_statistics_stay_within_the_supervision(scene):
    assert (await _agent_stats(scene, "agent_tesoro", "agent_tesoro")) is not None       # own figures
    assert (await _agent_stats(scene, "sup_nosite", "agent_tesoro_site")) is not None    # entity-wide supervisor
    exc = await _raises(ErrorCode.AGENT_NOT_FOUND, _agent_stats(scene, "sup_tesoro", "agent_ayunt"))
    assert exc.status_code == 404
    await _raises(ErrorCode.AGENT_NOT_FOUND, _agent_stats(scene, "sup_site", "agent_tesoro"))  # other site
    await _raises(ErrorCode.SUPERVISOR_REQUIRED, _agent_stats(scene, "agent_tesoro", "agent_tesoro_site"))
    for call in (stats.get_agent_performance(agent_profile_id=scene.profiles["agent_ayunt"],
                                             current_user=scene.users["sup_tesoro"], db=scene.conn, _=None),
                 stats.get_agent_trends(agent_profile_id=scene.profiles["agent_ayunt"], period_days=30,
                                        granularity="daily", current_user=scene.users["sup_tesoro"],
                                        db=scene.conn, _=None)):
        await _raises(ErrorCode.AGENT_NOT_FOUND, call)


# ─── treasury context ────────────────────────────────────────────────────


async def _grant(scene, who, *, granted=True, expires_at=None):
    await scene.conn.execute(
        """INSERT INTO user_permissions (user_id, permission_id, granted, expires_at)
           SELECT $1, id, $2, $3 FROM permissions WHERE name = 'treasury.view_all'""",
        UUID(scene.users[who].id), granted, expires_at)


async def test_treasury_view_all_resolves_without_profile_and_honours_overrides(scene):
    admin = await treasury._get_treasury_context(scene.conn, scene.users["admin"].id)
    assert admin.has_global_scope and not admin.has_profile and admin.entity_filter is None

    await scene.person("granted", profile=False)
    await _grant(scene, "granted")
    assert (await treasury._get_treasury_context(scene.conn, scene.users["granted"].id)).has_global_scope

    await scene.person("expired", profile=False)
    await _grant(scene, "expired", expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=1))
    assert not (await treasury._get_treasury_context(scene.conn, scene.users["expired"].id)).has_global_scope

    await scene.person("revoked", entity="TESORO", supervisor=True, role_code="supervisor_tesoro")
    before = await treasury._get_treasury_context(scene.conn, scene.users["revoked"].id)
    await _grant(scene, "revoked", granted=False)
    after = await treasury._get_treasury_context(scene.conn, scene.users["revoked"].id)
    assert before.has_global_scope and not after.has_global_scope
    assert after.entity_filter == "TESORO"


async def test_treasury_scope_fails_closed_without_entity_or_site(scene):
    nobody = await treasury._get_treasury_context(scene.conn, scene.users["no_profile"].id)
    assert nobody.entity_filter == NO_ENTITY
    nosite = await treasury._get_treasury_context(scene.conn, scene.users["sup_nosite"].id)
    assert nosite.get_effective_location(str(scene.tesoro_main)) == NO_SITE
    site = await treasury._get_treasury_context(scene.conn, scene.users["sup_site"].id)
    assert site.get_effective_location(str(scene.tesoro_main)) == str(scene.tesoro_other)
    main = await treasury._get_treasury_context(scene.conn, scene.users["sup_tesoro"].id)
    assert main.get_effective_location(str(scene.tesoro_other)) == str(scene.tesoro_other)
    assert main.get_effective_location() is None


async def test_rule_writes_need_a_supervisor(scene):
    rule = await _create(scene, "sup_tesoro", entity_id="TESORO")
    exc = await _raises(ErrorCode.SUPERVISOR_REQUIRED, routes.activate_rule(
        rule_id=rule.id, current_user=scene.users["agent_tesoro"], db=scene.conn, _=None))
    assert exc.status_code == 403
    # reading stays open within the scope
    assert (await routes.get_rule(rule_id=rule.id, current_user=scene.users["agent_tesoro"],
                                  db=scene.conn, _=None)).id == rule.id


async def test_repository_never_edits_an_archived_rule(scene):
    rule = await _create(scene, "sup_tesoro", entity_id="TESORO")
    repo = RulesRepository()
    await repo.archive(scene.conn, rule.id, updated_by=UUID(scene.users["sup_tesoro"].id))
    assert await repo.update(scene.conn, rule.id, AssignmentRuleUpdate(priority=7),
                             updated_by=UUID(scene.users["sup_tesoro"].id)) is None
    assert await repo.activate(scene.conn, rule.id) is None


async def test_treasury_export_needs_an_entity_scope(scene):
    from fastapi import BackgroundTasks

    request = treasury.ExportCreateRequest(export_type="ministry_report", period_start="2026-01-01",
                                           period_end="2026-01-31")
    with pytest.raises(HTTPException) as exc:
        await treasury.generate_treasury_export(request=request, background_tasks=BackgroundTasks(),
                                                db=scene.conn, current_user=scene.users["no_profile"], _=None)
    assert exc.value.status_code == 403 and "entity scope" in exc.value.detail
