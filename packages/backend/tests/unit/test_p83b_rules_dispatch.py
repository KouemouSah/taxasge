# -*- coding: utf-8 -*-
"""Dispatcher side of the rules scope (P8-3b), without a database.

- select_agent loads the rules of the file's entity (resolved from the code
  or, failing that, from the entity id) — never every entity's rules;
- auto_assign hands the request's workflow and site to the rules engine;
- no treasury list falls back to "every entity" for a caller without entity.
"""

import inspect
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from app.modules.assignment.services.auto_assignment_service import AutoAssignmentService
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
                                            "entity_location_id": site, "batch_id": None})
    select = AsyncMock(return_value=None)
    with patch.object(transitions, "excluded_profiles", AsyncMock(return_value=[])), \
         patch.object(AutoAssignmentService, "select_agent", select):
        assert await transitions.auto_assign(conn, uuid4()) is None
    kwargs = select.await_args.kwargs
    assert kwargs["item_data"] == {"workflow_code": "CONTRATO_OBRA", "entity_code": "TESORO",
                                   "entity_location_id": str(site)}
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
