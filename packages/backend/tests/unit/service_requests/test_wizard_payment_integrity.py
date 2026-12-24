"""
Wizard payment integrity: the amount charged is recomputed server-side.

Regression tests for the "frozen price" flaw: prepare-payment stored a quote
in the session and initiate-payment charged it as-is, even after the citizen
edited the request (e.g. prepare with 1 driving-licence class, add 2 more,
pay for 1). They also cover the blocking business rules of the form steps,
which were never re-run server-side before payment, and the per-session
payment lock.
"""

import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.modules.service_requests.models.wizard_session import WizardSessionStatus
from app.modules.service_requests.services.wizard_session_service import (
    WizardPersistError,
    WizardSessionError,
    WizardSessionService,
)
from app.modules.service_requests.workflows.workflow_interface import (
    StepType,
    ValidationResult,
)

# The services package re-exports an instance under the module's name.
wss_module = importlib.import_module(
    "app.modules.service_requests.services.wizard_session_service"
)

CLASS_PRICE = 15000
SESSION_ID = "s-integrity"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _Store:
    """Session store with the preview_cache contract (get / set / delete)."""

    def __init__(self):
        self.data = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ttl_seconds=1800):
        self.data[key] = value
        return True

    async def delete(self, key):
        return self.data.pop(key, None) is not None


class _LockCache:
    """Shared-cache contract used by the payment lock (atomic incr)."""

    def __init__(self):
        self.counters = {}

    async def incr(self, key, amount=1):
        self.counters[key] = self.counters.get(key, 0) + amount
        return self.counters[key]

    async def expire(self, key, ttl):
        return True

    async def delete(self, key):
        return self.counters.pop(key, None) is not None


class _Workflow:
    """Workflow whose price depends on the selected classes and which blocks
    applicants under 18 on its form step (like conducir)."""

    service_name_es = "Permiso de conducir"
    requires_appointment = False

    def validate_documents(self, context):
        return []

    def get_steps(self, context=None):
        return [
            SimpleNamespace(step_number=1, step_type=StepType.DOCUMENT_UPLOAD),
            SimpleNamespace(step_number=2, step_type=StepType.FORM_REVIEW),
        ]

    def validate_step(self, step_number, context):
        if step_number == 2 and int(context.form_data.get("age", 0)) < 18:
            return [ValidationResult(
                is_valid=False, rule_id="min_age", severity="error",
                message_es="Edad mínima no alcanzada", field_name="age",
            )]
        return []


async def _fake_tariff(db, workflow, context):
    classes = set(context.form_data.get("select_classes") or [])
    return {
        "base_amount": CLASS_PRICE * len(classes),
        "supplements_total": 0,
        "total_amount": CLASS_PRICE * len(classes),
        "currency": "XAF",
    }


@pytest.fixture
def lock_cache(monkeypatch):
    cache = _LockCache()
    monkeypatch.setattr("app.core.cache.get_cache", lambda: cache)
    return cache


@pytest.fixture
def svc(monkeypatch, lock_cache):
    service = object.__new__(WizardSessionService)
    service.session_ttl = 1800
    service.cache = _Store()
    monkeypatch.setattr(wss_module.tariff_calculator, "calculate", _fake_tariff)
    monkeypatch.setattr(
        wss_module.workflow_engine, "get_workflow_by_string", lambda code: _Workflow()
    )
    # prepare-payment lists payment methods: irrelevant here
    monkeypatch.setattr(
        "app.modules.payments.services.connectors.provider_service.citizen_methods_info",
        AsyncMock(return_value=[]),
    )
    return service


@pytest.fixture
def user_id():
    return uuid4()


def _seed(svc, user_id, **overrides):
    session = {
        "session_id": SESSION_ID,
        "user_id": str(user_id),
        "workflow_code": "test_integrity_wf",
        "status": WizardSessionStatus.ACTIVE.value,
        "solicitud_type": "expedicion",
        "form_data": {"select_classes": ["B"], "age": 30},
        "extracted_data": {"dip": {"nombre": "X"}},
        "documents": {"dip": {"document_code": "dip"}},
        "created_at": "2026-12-23T10:00:00+00:00",
    }
    session.update(overrides)
    svc.cache.data[svc._get_cache_key(SESSION_ID)] = session
    return session


def _stored(svc):
    return svc.cache.data[svc._get_cache_key(SESSION_ID)]


def _db():
    return MagicMock()


# ---------------------------------------------------------------------------
# 1. An edit voids the quote
# ---------------------------------------------------------------------------

class TestEditVoidsQuote:

    @pytest.mark.asyncio
    async def test_prepare_quotes_the_current_selection(self, svc, user_id):
        _seed(svc, user_id)
        result = await svc.prepare_for_payment(SESSION_ID, user_id, _db())
        assert result.ready_for_payment is True
        assert result.total_amount == CLASS_PRICE
        assert _stored(svc)["status"] == WizardSessionStatus.READY_FOR_PAYMENT.value

    @pytest.mark.asyncio
    async def test_form_edit_after_prepare_voids_quote(self, svc, user_id):
        _seed(svc, user_id)
        await svc.prepare_for_payment(SESSION_ID, user_id, _db())

        await svc.save_form_data(
            SESSION_ID, user_id, {"select_classes": ["B", "C", "D"]}
        )

        stored = _stored(svc)
        assert stored["status"] == WizardSessionStatus.ACTIVE.value
        assert "tariff" not in stored

    @pytest.mark.asyncio
    async def test_document_confirmation_after_prepare_voids_quote(self, svc, user_id):
        _seed(svc, user_id)
        await svc.prepare_for_payment(SESSION_ID, user_id, _db())

        await svc.confirm_document(SESSION_ID, user_id, "dip", {"nombre": "Y"})

        assert _stored(svc)["status"] == WizardSessionStatus.ACTIVE.value
        assert "tariff" not in _stored(svc)

    @pytest.mark.asyncio
    async def test_document_deletion_after_prepare_voids_quote(self, svc, user_id):
        _seed(svc, user_id)
        await svc.prepare_for_payment(SESSION_ID, user_id, _db())

        await svc.delete_document(SESSION_ID, user_id, "dip")

        assert _stored(svc)["status"] == WizardSessionStatus.ACTIVE.value
        assert "tariff" not in _stored(svc)

    @pytest.mark.asyncio
    async def test_paying_after_an_edit_requires_a_new_prepare(self, svc, user_id):
        _seed(svc, user_id)
        await svc.prepare_for_payment(SESSION_ID, user_id, _db())
        await svc.save_form_data(
            SESSION_ID, user_id, {"select_classes": ["B", "C", "D"]}
        )
        svc._persist_session_data = AsyncMock()

        with pytest.raises(WizardSessionError) as exc:
            await svc.initiate_payment(SESSION_ID, user_id, _db(), "cash")

        assert exc.value.code == "NOT_READY_FOR_PAYMENT"
        svc._persist_session_data.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_prepare_with_errors_clears_a_previous_ready_status(self, svc, user_id):
        # Was: status stayed READY_FOR_PAYMENT when a later prepare failed.
        _seed(svc, user_id, status=WizardSessionStatus.READY_FOR_PAYMENT.value,
              form_data={"select_classes": ["B"], "age": 15})

        result = await svc.prepare_for_payment(SESSION_ID, user_id, _db())

        assert result.ready_for_payment is False
        assert _stored(svc)["status"] == WizardSessionStatus.ACTIVE.value


# ---------------------------------------------------------------------------
# 2. Payment recomputes the price from the persisted snapshot
# ---------------------------------------------------------------------------

class TestPaymentRecomputes:

    @pytest.mark.asyncio
    async def test_stale_quote_is_refused_with_tariff_changed(self, svc, user_id):
        # READY session whose quote no longer matches its content (any path
        # that bypassed invalidation: concurrent write, tariff edited by admin).
        _seed(svc, user_id,
              status=WizardSessionStatus.READY_FOR_PAYMENT.value,
              tariff={"total_amount": CLASS_PRICE, "currency": "XAF"},
              form_data={"select_classes": ["B", "C", "D"], "age": 30})
        svc._persist_session_data = AsyncMock()

        with pytest.raises(WizardSessionError) as exc:
            await svc.initiate_payment(SESSION_ID, user_id, _db(), "cash")

        assert exc.value.code == "TARIFF_CHANGED"
        svc._persist_session_data.assert_not_awaited()
        stored = _stored(svc)
        assert stored["status"] == WizardSessionStatus.ACTIVE.value
        assert "tariff" not in stored

    @pytest.mark.asyncio
    async def test_charged_amount_is_the_recomputed_one(self, svc, user_id):
        _seed(svc, user_id, form_data={"select_classes": ["B", "C", "D"], "age": 30})
        await svc.prepare_for_payment(SESSION_ID, user_id, _db())

        captured = {}

        async def persist(db, session, comment):
            captured["tariff"] = dict(session["tariff"])
            raise RuntimeError("stop after the amount check")

        svc._persist_session_data = persist
        svc._rollback_firebase_uploads = AsyncMock()

        with pytest.raises(WizardPersistError):
            await svc.initiate_payment(SESSION_ID, user_id, _db(), "cash")

        assert captured["tariff"]["total_amount"] == 3 * CLASS_PRICE

    @pytest.mark.asyncio
    async def test_blocking_form_rule_is_enforced_at_payment(self, svc, user_id):
        # The age rule lives in validate_step, which no wizard endpoint ran.
        _seed(svc, user_id,
              status=WizardSessionStatus.READY_FOR_PAYMENT.value,
              tariff={"total_amount": CLASS_PRICE, "currency": "XAF"},
              form_data={"select_classes": ["B"], "age": 15})
        svc._persist_session_data = AsyncMock()

        with pytest.raises(WizardPersistError) as exc:
            await svc.initiate_payment(SESSION_ID, user_id, _db(), "cash")

        assert exc.value.code == "VALIDATION_ERRORS"
        assert any(e["rule_id"] == "min_age" for e in exc.value.details["errors"])
        svc._persist_session_data.assert_not_awaited()
        assert _stored(svc)["status"] == WizardSessionStatus.ACTIVE.value

    @pytest.mark.asyncio
    async def test_persist_endpoint_also_refuses_a_stale_quote(self, svc, user_id):
        _seed(svc, user_id,
              status=WizardSessionStatus.READY_FOR_PAYMENT.value,
              tariff={"total_amount": 0, "currency": "XAF"},
              form_data={"select_classes": ["B"], "age": 30})
        svc._persist_session_data = AsyncMock()

        with pytest.raises(WizardSessionError) as exc:
            await svc.persist_to_db(SESSION_ID, user_id, _db())

        assert exc.value.code == "TARIFF_CHANGED"
        svc._persist_session_data.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_persist_endpoint_requires_a_prepared_session(self, svc, user_id):
        # Was: "Allow even if not explicitly ready".
        _seed(svc, user_id)
        svc._persist_session_data = AsyncMock()

        with pytest.raises(WizardSessionError) as exc:
            await svc.persist_to_db(SESSION_ID, user_id, _db())

        assert exc.value.code == "NOT_READY_FOR_PAYMENT"
        svc._persist_session_data.assert_not_awaited()


# ---------------------------------------------------------------------------
# 3. Locking
# ---------------------------------------------------------------------------

class TestLocking:

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [
        WizardSessionStatus.PAYMENT_INITIATED.value,
        WizardSessionStatus.PERSISTED.value,
    ])
    async def test_edits_are_refused_while_payment_runs(self, svc, user_id, status):
        _seed(svc, user_id, status=status)

        with pytest.raises(WizardSessionError) as exc:
            await svc.save_form_data(SESSION_ID, user_id, {"select_classes": ["B", "C"]})
        assert exc.value.code == "SESSION_LOCKED"

        with pytest.raises(WizardSessionError) as exc:
            await svc.delete_document(SESSION_ID, user_id, "dip")
        assert exc.value.code == "SESSION_LOCKED"

        with pytest.raises(WizardSessionError) as exc:
            await svc.prepare_for_payment(SESSION_ID, user_id, _db())
        assert exc.value.code == "SESSION_LOCKED"

    @pytest.mark.asyncio
    async def test_second_concurrent_payment_is_refused(self, svc, user_id, lock_cache):
        _seed(svc, user_id)
        held = await svc._acquire_payment_lock(SESSION_ID)
        svc._persist_session_data = AsyncMock()

        with pytest.raises(WizardSessionError) as exc:
            await svc.initiate_payment(SESSION_ID, user_id, _db(), "cash")

        assert exc.value.code == "PAYMENT_IN_PROGRESS"
        svc._persist_session_data.assert_not_awaited()
        await svc._release_payment_lock(held)

    @pytest.mark.asyncio
    async def test_lock_is_released_after_a_refused_payment(self, svc, user_id, lock_cache):
        _seed(svc, user_id)  # not prepared → refused

        for _ in range(2):  # the second attempt is not blocked by a stale lock
            with pytest.raises(WizardSessionError) as exc:
                await svc.initiate_payment(SESSION_ID, user_id, _db(), "cash")
            assert exc.value.code == "NOT_READY_FOR_PAYMENT"
        assert lock_cache.counters == {}

    @pytest.mark.asyncio
    async def test_lock_backend_failure_fails_closed(self, svc, user_id, monkeypatch):
        broken = _LockCache()
        broken.incr = AsyncMock(side_effect=ConnectionError("redis down"))
        monkeypatch.setattr("app.core.cache.get_cache", lambda: broken)
        _seed(svc, user_id)
        svc._persist_session_data = AsyncMock()

        with pytest.raises(WizardSessionError) as exc:
            await svc.initiate_payment(SESSION_ID, user_id, _db(), "cash")

        assert exc.value.code == "PAYMENT_LOCK_UNAVAILABLE"
        svc._persist_session_data.assert_not_awaited()


# ---------------------------------------------------------------------------
# 4. Every registered workflow survives the server-side re-check
# ---------------------------------------------------------------------------

def _registered_codes():
    from app.modules.service_requests.services.workflow_engine import workflow_engine
    return sorted(code.value for code in workflow_engine.get_all_workflows())


@pytest.mark.asyncio
@pytest.mark.parametrize("code", _registered_codes())
async def test_readiness_evaluation_runs_on_every_workflow(code, monkeypatch, lock_cache):
    """validate_step is now run on every FORM_REVIEW step before payment: an
    override that crashes on a sparse session would block that service."""
    from app.modules.service_requests.services.workflow_engine import workflow_engine

    monkeypatch.setattr(wss_module.tariff_calculator, "calculate", _fake_tariff)
    service = object.__new__(WizardSessionService)
    workflow = workflow_engine.get_workflow_by_string(code)
    session = {
        "user_id": str(uuid4()),
        "workflow_code": code,
        "solicitud_type": "expedicion",
        "form_data": {},
        "extracted_data": {},
        "documents": {},
    }

    readiness = await service._evaluate_payment_readiness(session, workflow, MagicMock())

    assert set(readiness) == {"tariff", "errors", "warnings", "missing_documents", "ready"}


# ---------------------------------------------------------------------------
# 5. HTTP mapping
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("code", [
    "TARIFF_CHANGED", "SESSION_LOCKED", "PAYMENT_IN_PROGRESS", "NOT_READY_FOR_PAYMENT",
])
def test_state_conflicts_map_to_409(code):
    from app.modules.service_requests.api.wizard_session_routes import _handle_session_error

    with pytest.raises(HTTPException) as exc:
        _handle_session_error(WizardSessionError("x", code))
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == code


def test_validation_errors_stay_422():
    from app.modules.service_requests.api.wizard_session_routes import _handle_session_error

    with pytest.raises(HTTPException) as exc:
        _handle_session_error(WizardPersistError("x", "VALIDATION_ERRORS", {"errors": []}))
    assert exc.value.status_code == 422
