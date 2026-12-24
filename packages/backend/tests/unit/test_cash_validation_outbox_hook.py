"""Counter cash validation: the in-transaction hook enqueues the assignment
outbox with the real signature.

Regression: the hook called ``assignment_outbox_service.enqueue(conn=...)``
while the parameter is ``db``. The TypeError was raised inside the payment
validation transaction, so every cash validation of a service request was
rolled back. The hook is executed here against an autospec of ``enqueue``:
a keyword the real method does not accept fails the test.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, create_autospec, patch
from uuid import uuid4

import pytest

from app.modules.service_requests.api import admin_routes
from app.modules.service_requests.services.assignment_outbox_service import (
    AssignmentOutboxService,
)


class _HookConn:
    """Connection given to the hook: every query succeeds."""

    def __init__(self, sr_row):
        self.sr_row = sr_row
        self.executed = []

    async def execute(self, sql, *args):
        self.executed.append(sql)
        return "UPDATE 1"

    async def fetchrow(self, sql, *args):
        return self.sr_row

    async def fetchval(self, sql, *args):
        return None


@pytest.mark.asyncio
async def test_validation_hook_enqueues_outbox_with_real_signature():
    payment_id = str(uuid4())
    sr_id = uuid4()
    payment_row = {
        "id": payment_id,
        "service_request_id": sr_id,
        "workflow_status": "pending_agent_review",
        "sla_target_date": None,
        "assigned_agent_id": None,
        "entity_code": "TESORO",
    }
    route_db = SimpleNamespace(fetchrow=AsyncMock(return_value=payment_row))
    hook_conn = _HookConn(
        {"workflow_code": "WF_TEST", "entity_code": "CNEDOGE_PASAPORTE", "entity_location_id": None}
    )

    # Autospec of the bound method: unknown keywords raise TypeError.
    real_service = AssignmentOutboxService()
    enqueue = create_autospec(real_service.enqueue, return_value=uuid4())
    hook_errors = []

    async def fake_validate_manual_payment(**kwargs):
        try:
            await kwargs["in_tx"](hook_conn, {"id": payment_id})
        except Exception as exc:  # the processor would roll back here
            hook_errors.append(exc)
        return SimpleNamespace(paid=False, status=SimpleNamespace(value="pending"), error="stop")

    registry = SimpleNamespace(validate_manual_payment=fake_validate_manual_payment)
    tctx = SimpleNamespace(has_profile=True, profile_id=uuid4())
    workload_repo = SimpleNamespace(
        increment_processed=AsyncMock(), increment_approved=AsyncMock(), update_sla_stats=AsyncMock()
    )

    with patch.object(admin_routes, "_get_treasury_context", AsyncMock(return_value=tctx)), \
         patch.object(admin_routes, "_authorize_counter_action",
                      AsyncMock(return_value={"pending_agent_review"})), \
         patch.object(admin_routes, "_raise_if_concurrent", lambda r: None), \
         patch("app.modules.payments.services.processors.payment_processor_registry", registry), \
         patch("app.modules.agents.repositories.workload_repository.WorkloadRepository",
               lambda: workload_repo), \
         patch("app.modules.service_requests.services.assignment_outbox_service."
               "assignment_outbox_service", SimpleNamespace(enqueue=enqueue)):
        await admin_routes.validate_payment(
            payment_id=payment_id,
            body=admin_routes.PaymentValidationRequest(),
            db=route_db,
            current_user=SimpleNamespace(id=uuid4()),
            _=None,
        )

    assert hook_errors == []
    enqueue.assert_awaited_once()
    kwargs = enqueue.await_args.kwargs
    assert kwargs["db"] is hook_conn
    assert kwargs["service_request_id"] == sr_id
    assert kwargs["entity_code"] == "CNEDOGE_PASAPORTE"
    assert kwargs["payment_method"] == "cash"
