"""Entry paths into review delegate to the transition service / outbox (P8-2b).

The database behaviour is covered by tests/integration/db/test_review_entry_paths.py;
here the callers are run with their collaborators mocked, to pin:
  * the PAYMENT_COMPLETED handler only enqueues into the assignment outbox
    (single dispatch path), and only for a completed payment;
  * POST /submit leaves the free check to submit_for_review (under the row
    lock) and a refusal keeps its status (402 payment required);
  * "free" is a positive signal (tariff explicitly at 0), never a missing
    tariff or a computed total of 0; a draft update writes only a draft;
  * the appointment completion surfaces the guard's refusals;
  * booking an appointment after approval completes the file only when
    nothing is left to pay;
  * the new error codes are translated and mapped to their status.
"""

import importlib
from datetime import date, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.core.errors import ERROR_CATALOG, ErrorCode, _CODE_TO_STATUS
from app.modules.service_requests.api import agent_routes
from app.modules.service_requests.handlers import agent_queue_handler as handler_mod
from app.modules.service_requests.services import request_transitions as rt
from app.modules.service_requests.services.decision_effects import DecisionEffects

# the package re-exports the singleton under the module's name
srs_mod = importlib.import_module("app.modules.service_requests.services.service_request_service")

pytestmark = pytest.mark.asyncio


# ─── PAYMENT_COMPLETED handler ───────────────────────────────────────────────

def _conn_with(row):
    conn = MagicMock()
    conn.fetchrow = AsyncMock(return_value=row)
    return conn


async def _handle(row, payload):
    conn = _conn_with(row)
    enqueue = AsyncMock(return_value=uuid4())
    add_to_queue, auto_assign_item = AsyncMock(), AsyncMock()
    with patch.object(handler_mod, "get_db_connection", AsyncMock(return_value=conn)), \
         patch.object(handler_mod, "release_db_connection", AsyncMock()) as release, \
         patch("app.modules.service_requests.services.assignment_outbox_service."
               "assignment_outbox_service.enqueue", enqueue), \
         patch("app.modules.service_requests.services.agent_queue_service."
               "agent_queue_service.add_to_queue", add_to_queue), \
         patch("app.modules.assignment.services.auto_assignment_service."
               "AutoAssignmentService.auto_assign_item", auto_assign_item):
        await handler_mod.AgentQueueEventHandler().handle_payment_completed(payload)
    release.assert_awaited_once_with(conn)
    # the outbox processor is the single dispatch path: no direct queue / assignment here
    add_to_queue.assert_not_awaited()
    auto_assign_item.assert_not_awaited()
    return enqueue


async def test_payment_handler_only_enqueues_into_the_outbox():
    sr_id, loc = uuid4(), uuid4()
    row = {"id": sr_id, "reference": "SR-9", "workflow_code": "PASAPORTE_NUEVO", "entity_code": "CNEDOGE",
           "entity_location_id": loc, "payment_status": "completed"}
    enqueue = await _handle(row, {"service_request_id": str(sr_id), "payment_id": "p-1",
                                  "payment_method": "cash"})
    kwargs = enqueue.await_args.kwargs
    assert (kwargs["service_request_id"], kwargs["entity_code"], kwargs["entity_location_id"]) == (
        sr_id, "CNEDOGE", loc)
    assert (kwargs["payment_id"], kwargs["payment_method"]) == ("p-1", "cash")


async def test_payment_handler_skips_an_uncompleted_payment():
    row = {"id": uuid4(), "reference": "SR-9", "workflow_code": "PASAPORTE_NUEVO", "entity_code": "CNEDOGE",
           "entity_location_id": None, "payment_status": "pending"}
    enqueue = await _handle(row, {"service_request_id": str(row["id"])})
    enqueue.assert_not_awaited()


# ─── POST /submit ────────────────────────────────────────────────────────────

async def _submit(status, submit_side_effect=None):
    request_id, user_id = uuid4(), uuid4()
    request = {"id": request_id, "user_id": user_id, "status": status, "workflow_code": "LICENCIA_X",
               "solicitud_type": "expedicion", "reference": "SR-1"}
    svc = srs_mod.service_request_service
    tariff = AsyncMock(return_value={"total_amount": 0})
    submit = AsyncMock(side_effect=submit_side_effect)
    with patch.object(srs_mod.service_request_repository, "find_by_id", AsyncMock(return_value=request)), \
         patch.object(srs_mod.document_repository, "find_by_request", AsyncMock(return_value=[])), \
         patch.object(svc, "_get_required_documents", AsyncMock(return_value=[])), \
         patch.object(svc, "_extract_workflow_params", MagicMock(return_value={})), \
         patch.object(svc, "_build_response", AsyncMock(return_value="response")), \
         patch.object(srs_mod.tariff_service, "calculate", tariff), \
         patch.object(rt, "submit_for_review", submit):
        out = await svc.submit_request(MagicMock(), request_id, user_id)
    return out, tariff, submit, request


@pytest.mark.parametrize("status", ["DRAFT", "DOCUMENTS_REQUIRED"])
async def test_submit_leaves_the_free_check_to_the_transition(status):
    """No computed total is handed over: the free check (explicit zero
    tariff) runs inside submit_for_review, under the row lock."""
    out, tariff, submit, request = await _submit(status)
    assert out == "response"
    tariff.assert_not_awaited()
    assert submit.await_args.kwargs == {"citizen_user_id": request["user_id"]}


async def test_submit_of_a_paid_draft_is_refused_with_402():
    with pytest.raises(HTTPException) as exc:
        await _submit("DRAFT", rt.TransitionError("payment_required", "pay first", 402))
    assert exc.value.status_code == 402
    assert exc.value.error_code == ErrorCode.PAYMENT_REQUIRED


# ─── free of charge: positive, fail-closed signal ────────────────────────────

def _predefined(fixed_amounts, *, tariff_type=None, supplements=(), override=None):
    from app.modules.service_requests.models.enums import TariffType
    from app.modules.service_requests.workflows.workflow_interface import (
        PredefinedWorkflow, SupplementDefinition, TariffConfig,
    )

    attrs = {} if override is None else {override: lambda self, *a, **k: 0}
    cls = type("FakeWorkflow", (PredefinedWorkflow,), attrs)
    cls.__abstractmethods__ = frozenset()  # only the tariff part is exercised
    wf = cls.__new__(cls)
    wf._tariff_config = None if fixed_amounts is None else TariffConfig(
        tariff_type=tariff_type or TariffType.FIXED, fixed_amounts=fixed_amounts,
        supplements=[SupplementDefinition(code=c, name_es=c, unit_price=1000) for c in supplements],
    )
    return wf


def _free(wf, solicitud="expedicion"):
    from app.modules.service_requests.models.enums import SolicitudType
    from app.modules.service_requests.services.free_of_charge import _predefined_is_free
    return _predefined_is_free(wf, SolicitudType(solicitud))


def test_an_explicit_zero_tariff_is_free():
    assert _free(_predefined({"EXPEDICION": 0})) is True


@pytest.mark.parametrize("wf, solicitud", [
    (_predefined(None), "expedicion"),                              # no tariff configured
    (_predefined({}), "expedicion"),                                # key missing (get_amount -> 0)
    (_predefined({"EXPEDICION": 0}), "duplicado"),                  # other solicitud type
    (_predefined({"EXPEDICION": 5000}), "expedicion"),
    (_predefined({"EXPEDICION": 0}, supplements=("TIMBRE",)), "expedicion"),
    (_predefined({"RENOVACION": 0, "PERDIDA": 9000}), "renovacion"),  # motive-priced renewal
    (_predefined({"EXPEDICION": 0}, override="get_tariff"), "expedicion"),
    (_predefined({"EXPEDICION": 0}, override="get_tariff_breakdown"), "expedicion"),
])
def test_anything_short_of_an_explicit_zero_is_paid(wf, solicitud):
    assert _free(wf, solicitud) is False


def test_a_non_fixed_tariff_at_zero_is_paid():
    from app.modules.service_requests.models.enums import TariffType
    assert _free(_predefined({"EXPEDICION": 0}, tariff_type=TariffType.PERCENTAGE)) is False


async def test_an_unknown_solicitud_type_or_workflow_is_paid():
    from app.modules.service_requests.services.free_of_charge import is_free_of_charge
    conn = MagicMock()
    assert await is_free_of_charge(conn, "FP_VERIFICACION_FUNCIONARIO", "bogus") is False
    assert await is_free_of_charge(conn, None, "expedicion") is False


# ─── update_request ──────────────────────────────────────────────────────────

async def _update(form_data, updated_row):
    request_id, user_id = uuid4(), uuid4()
    request = {"id": request_id, "user_id": user_id, "status": "DRAFT", "reference": "SR-1"}
    db = MagicMock()
    db.fetchrow = AsyncMock(return_value=updated_row)
    svc = srs_mod.service_request_service
    with patch.object(srs_mod.service_request_repository, "find_by_id", AsyncMock(return_value=request)), \
         patch.object(svc, "_get_required_documents", AsyncMock(return_value=[])), \
         patch.object(svc, "_extract_workflow_params", MagicMock(return_value={})), \
         patch.object(svc, "_build_response", AsyncMock(return_value="response")):
        out = await svc.update_request(db, request_id, user_id, form_data=form_data)
    return out, db


async def test_update_refuses_an_unknown_solicitud_type():
    with pytest.raises(HTTPException) as exc:
        await _update({"solicitud_type": "gratis"}, None)
    assert exc.value.status_code == 400


async def test_update_writes_only_a_draft():
    """Submitted between the check and the write: nothing written, 409."""
    with pytest.raises(HTTPException) as exc:
        await _update({"solicitud_type": "EXPEDICION"}, None)
    assert exc.value.status_code == 409


async def test_update_of_a_draft_goes_through():
    out, db = await _update({"solicitud_type": "EXPEDICION"}, {"id": uuid4(), "workflow_code": "X"})
    assert out == "response"
    sql, *args = db.fetchrow.await_args.args
    assert "AND status = 'DRAFT'" in sql and "expedicion" in args


# ─── appointment completion ──────────────────────────────────────────────────

async def _complete(side_effect=None, result=None):
    complete = AsyncMock(side_effect=side_effect, return_value=result)
    scope = SimpleNamespace(require_request_of=AsyncMock())
    with patch.object(rt, "complete_appointment", complete):
        out = await agent_routes.complete_appointment_by_reservation(
            reservation_id=uuid4(), notes="seen", db=MagicMock(), scope=scope,
            current_user=SimpleNamespace(id=uuid4()), _=None)
    return out, complete


async def test_appointment_completion_returns_the_new_status():
    out, complete = await _complete(result={"new_status": "COMPLETED"})
    assert out == {"message": "Appointment completed", "new_status": "COMPLETED"}
    assert complete.await_args.kwargs["notes"] == "seen"


@pytest.mark.parametrize("code,status,error_code", [
    ("decision_pending", 409, ErrorCode.DECISION_PENDING),
    ("payment_pending", 409, ErrorCode.PAYMENT_PENDING),
    ("already_completed", 409, ErrorCode.ALREADY_PROCESSED),
    ("not_found", 404, ErrorCode.NOT_FOUND),
])
async def test_appointment_completion_refusals(code, status, error_code):
    with pytest.raises(HTTPException) as exc:
        await _complete(side_effect=rt.TransitionError(code, "refused", 404 if code == "not_found" else 409))
    assert exc.value.status_code == status
    assert exc.value.error_code == error_code


# ─── auto-advance after approval ─────────────────────────────────────────────

def _effects():
    return DecisionEffects(
        request_id=uuid4(), request_ref="SR-1", workflow_code="PASAPORTE_NUEVO", user_id=uuid4(),
        form_data_raw={}, batch_id=None, existing_cita=None, new_status="DOSSIER_VALIDE",
        actor_name="Ana", actor_id=str(uuid4()),
    )


async def _after_approve(settled: bool):
    db = MagicMock()
    db.fetchrow = AsyncMock(return_value={"requires_appointment": True, "name_es": "Pasaporte"})
    db.fetchval = AsyncMock(return_value=uuid4())
    db.execute = AsyncMock()
    tx = MagicMock()
    tx.__aenter__ = AsyncMock(return_value=None)
    tx.__aexit__ = AsyncMock(return_value=False)
    db.transaction = MagicMock(return_value=tx)
    reservation = SimpleNamespace(appointment_date=date(2027, 1, 4), appointment_time=time(9, 0),
                                  appointment_location="Malabo")
    effects = _effects()
    with patch("app.modules.service_requests.services.decision_effects.appointment_scheduler."
               "reserve_appointment", AsyncMock(return_value=reservation)), \
         patch.object(rt, "is_settled", AsyncMock(return_value=settled)):
        status, info = await effects.after_approve(db)
    return status, info, db


async def test_booking_completes_a_settled_file():
    status, info, db = await _after_approve(settled=True)
    assert status == "COMPLETED" and info["location"] == "Malabo"
    db.fetchval.assert_awaited_once()


async def test_booking_does_not_complete_an_unpaid_file():
    status, info, db = await _after_approve(settled=False)
    assert status == "DOSSIER_VALIDE" and info["location"] == "Malabo"
    db.fetchval.assert_not_awaited()


# ─── error codes ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("code,status", [
    (ErrorCode.PAYMENT_REQUIRED, 402), (ErrorCode.DECISION_PENDING, 409), (ErrorCode.PAYMENT_PENDING, 409),
])
def test_new_error_codes_are_translated(code, status):
    assert set(ERROR_CATALOG[code]) == {"es", "fr", "en"}
    assert _CODE_TO_STATUS[code] == status


def test_submit_refusal_maps_to_the_translated_error():
    err = rt.http_error(rt.TransitionError("payment_required", "x", 402))
    assert (err.status_code, err.detail) == (402, "Esta solicitud debe pagarse antes de su revisión")
    err = rt.http_error(rt.TransitionError("forbidden", "x", 403))
    assert (err.status_code, err.error_code) == (403, ErrorCode.ACCESS_DENIED)
