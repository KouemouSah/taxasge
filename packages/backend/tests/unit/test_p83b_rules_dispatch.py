# -*- coding: utf-8 -*-
"""Dispatcher side of the rules scope (P8-3b), without a database.

- select_agent loads the rules of the file's entity (resolved from the code
  or, failing that, from the entity id) — never every entity's rules;
- auto_assign hands the request's workflow, site, amount and priority to the
  rules engine;
- the rule contract only accepts keys the engine evaluates;
- with no matching rule the multi-criteria scoring decides (the engine used to
  return a load-balance pick, which made the scoring unreachable);
- no treasury list falls back to "every entity" for a caller without entity.
"""

import inspect
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.modules.assignment.models.agent_workload import AgentWorkload
from app.modules.assignment.models.assignment_rule import (
    AssignmentRule, AssignmentRuleCreate, AssignmentRuleUpdate,
)
from app.modules.assignment.services.auto_assignment_service import AutoAssignmentService
from app.modules.assignment.services.rules_engine import RulesEngine
from app.modules.service_requests.services import request_transitions as transitions

pytestmark = pytest.mark.asyncio

BACKEND = Path(__file__).resolve().parents[2]


def _service():
    rules_repo = MagicMock()
    rules_repo.get_active_rules = AsyncMock(return_value=[])
    workload = MagicMock()
    workload.get_available_agents = AsyncMock(return_value=[])  # stops right after the rules
    workload._get_entity_id_by_code = AsyncMock(return_value=uuid4())
    return AutoAssignmentService(MagicMock(), workload, rules_repo, MagicMock()), rules_repo


async def test_select_agent_loads_the_rules_of_the_file_entity():
    service, rules_repo = _service()
    await service.select_agent(MagicMock(), item_id=uuid4(), item_type="service_request",
                               item_data={}, entity_code="TESORO")
    rules_repo.get_active_rules.assert_awaited_once()
    assert rules_repo.get_active_rules.await_args.kwargs == {"entity_code": "TESORO"}


async def test_select_agent_resolves_the_entity_code_from_the_entity_id():
    service, rules_repo = _service()
    db = MagicMock()
    db.fetchval = AsyncMock(return_value="DGT")
    entity_id = uuid4()
    await service.select_agent(db, item_id=uuid4(), item_type="x", item_data={}, entity_id=str(entity_id))
    assert db.fetchval.await_args.args[1] == entity_id
    assert rules_repo.get_active_rules.await_args.kwargs == {"entity_code": "DGT"}


async def test_select_agent_without_entity_gets_global_rules_only():
    service, rules_repo = _service()
    await service.select_agent(MagicMock(), item_id=uuid4(), item_type="x", item_data={},
                               workflow_code="PASAPORTE_NUEVO")
    assert rules_repo.get_active_rules.await_args.kwargs == {"entity_code": None}


async def test_auto_assign_gives_the_rules_engine_the_workflow_and_the_site():
    site = uuid4()
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value={"workflow_code": "CONTRATO_OBRA", "entity_code": "TESORO",
                                            "entity_location_id": site, "batch_id": None,
                                            "priority": "URGENT", "total_amount": "150000.00"})
    select = AsyncMock(return_value=None)
    with patch.object(transitions, "excluded_profiles", AsyncMock(return_value=[])), \
         patch.object(AutoAssignmentService, "select_agent", select):
        assert await transitions.auto_assign(conn, uuid4()) is None
    kwargs = select.await_args.kwargs
    assert kwargs["item_data"] == {"workflow_code": "CONTRATO_OBRA", "entity_code": "TESORO",
                                   "entity_location_id": str(site), "amount": 150000.0}
    assert kwargs["priority_level"] == 9
    assert "entity_type" not in kwargs and kwargs["entity_code"] == "TESORO"


def test_no_treasury_list_falls_back_to_every_entity():
    """Every treasury list filters through TreasuryAgentContext.entity_filter
    (NO_ENTITY for a caller without entity). The old idiom gave such a caller
    no filter at all."""
    src = (BACKEND / "app/modules/service_requests/api/admin_routes.py").read_text(encoding="utf-8")
    assert not re.search(r"has_global_scope\s+or\s+not\s+tctx\.entity_code", src)
    assert not re.search(r"not\s+tctx\.has_global_scope\s+and\s+tctx\.entity_code\s*:", src)


def test_rules_engine_keeps_no_unscoped_rule_loader():
    from app.modules.assignment.services import rules_engine

    src = inspect.getsource(rules_engine)
    assert ".get_active_rules(" not in src  # rules come scoped from the caller


# ── rule contract ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("conditions", [
    {"payment_methods": ["cash"]},            # never fed to the engine
    {"has_penalties": True},
    {"min_amount": 10, "max_amount": 5},
    {"min_priority": 11},
    {"item_types": []},
])
def test_rule_conditions_refuse_what_the_engine_cannot_match(conditions):
    with pytest.raises(ValidationError):
        AssignmentRuleCreate(name="r", entity_id="TESORO", conditions=conditions,
                             actions={"selection_strategy": "load_balance"})
    with pytest.raises(ValidationError):
        AssignmentRuleUpdate(conditions=conditions)


@pytest.mark.parametrize("actions", [{"strategy": "x"}, {"selection_strategy": "random"},
                                     {"max_workload_pct": 0}, {"selection_strategy": None}])
def test_rule_actions_refuse_unknown_or_empty(actions):
    with pytest.raises(ValidationError):
        AssignmentRuleCreate(name="r", entity_id="TESORO", actions=actions)


def test_rule_contract_keeps_known_keys_as_json():
    site = uuid4()
    data = AssignmentRuleCreate(
        name="r", entity_id="TESORO",
        conditions={"item_types": ["BUNDLE_PAYMENT"], "min_amount": 0, "entity_location_id": str(site)},
        actions={"selection_strategy": "specialization", "specializations": ["BUNDLE_PAYMENT"]},
    )
    assert data.conditions == {"item_types": ["BUNDLE_PAYMENT"], "min_amount": 0.0,
                               "entity_location_id": str(site)}
    assert data.actions == {"selection_strategy": "specialization", "specializations": ["BUNDLE_PAYMENT"]}


# ── engine ───────────────────────────────────────────────────────────────────

def _agent(load, specs=None):
    return AgentWorkload(agent_profile_id=uuid4(), agent_name="a", capacity_percentage=load,
                         specializations=specs or [])


def _rule(conditions, actions=None):
    from datetime import datetime, timezone
    return AssignmentRule(id=uuid4(), name="r", entity_type="treasury", entity_id="TESORO",
                          conditions=conditions, actions=actions or {"selection_strategy": "load_balance"},
                          status="active", created_by=uuid4(), created_at=datetime.now(timezone.utc))


def _engine():
    engine = RulesEngine(MagicMock())
    engine._track_rule_stats = AsyncMock()
    return engine


async def test_engine_defers_to_scoring_without_rule_or_match():
    engine, agents = _engine(), [_agent(10), _agent(50)]
    assert await engine.select_best_agent(MagicMock(), "service_request", {}, [], agents) is None
    miss = _rule({"item_types": ["OTHER"]})
    assert await engine.select_best_agent(MagicMock(), "service_request",
                                          {"workflow_code": "BUNDLE_PAYMENT"}, [miss], agents) is None


async def test_engine_compares_a_decimal_string_amount_numerically():
    engine, agents = _engine(), [_agent(10)]
    rule = _rule({"min_amount": 100000})
    picked = await engine.select_best_agent(MagicMock(), "obligation_processing",
                                            {"amount": "150000.00"}, [rule], agents)
    assert picked == agents[0].agent_profile_id
    assert await engine.select_best_agent(MagicMock(), "obligation_processing",
                                          {"amount": "99.5"}, [rule], agents) is None


async def test_specialization_strategy_matches_the_workflow_not_the_item_type():
    engine = _engine()
    generalist, specialist = _agent(0, ["OTHER"]), _agent(90, ["BUNDLE_PAYMENT"])
    rule = _rule({}, {"selection_strategy": "specialization"})
    picked = await engine.select_best_agent(MagicMock(), "obligation_processing",
                                            {"workflow_code": "BUNDLE_PAYMENT"}, [rule], [generalist, specialist])
    assert picked == specialist.agent_profile_id


async def test_select_agent_scores_when_no_rule_and_feeds_site_and_priority_to_rules():
    service, rules_repo = _service()
    agents = [_agent(10), _agent(20)]
    service.workload_repository.get_available_agents = AsyncMock(return_value=agents)
    site = uuid4()
    rules_repo.get_active_rules = AsyncMock(return_value=[_rule({"entity_location_id": str(site),
                                                                  "min_priority": 8})])
    service.rules_engine = _engine()
    scored = AsyncMock(return_value=agents[1].agent_profile_id)
    with patch.object(service, "_score_and_select", scored):
        # site + priority satisfied -> the rule decides (least loaded), no scoring
        got = await service.select_agent(MagicMock(), item_id=uuid4(), item_type="obligation_processing",
                                         item_data={}, entity_code="TESORO", entity_location_id=site,
                                         priority_level=9)
        assert got == agents[0].agent_profile_id and scored.await_count == 0
        # priority below the rule -> no match -> multi-criteria scoring
        got = await service.select_agent(MagicMock(), item_id=uuid4(), item_type="obligation_processing",
                                         item_data={}, entity_code="TESORO", entity_location_id=site,
                                         priority_level=5)
        assert got == agents[1].agent_profile_id and scored.await_count == 1
