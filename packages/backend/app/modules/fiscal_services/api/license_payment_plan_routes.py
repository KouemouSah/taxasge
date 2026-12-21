"""Licence payment options and instalment plans — citizen API (phase L3).

Prefix: /api/v1/licenses

Access: the licence company's owner or an active company member
(user_company_roles). Cancelling a plan that already has paid tranches is
reserved to holders of fiscal_service.manage_bundles (supervisors / admins).
Error bodies reuse the bundle workflow format:
{"code", "message_es", "message_fr", "message_en"}.
"""

import logging
from typing import Any, Dict, List, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel, Field

from app.core.phone import normalize_gq_phone
from app.core.rate_limit import rate_limit_dep
from app.database.connection import get_database
from app.modules.auth.dependencies import get_current_user
from app.modules.fiscal_services.api.bundle_workflow_routes import (
    _error_detail,
    _error_status,
)
from app.modules.fiscal_services.services.licence_payment_service import (
    LicencePaymentService,
)
from app.modules.permissions.services.permission_service import get_permission_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/licenses", tags=["licence-payment-plans"])

MANUAL_OR_GATEWAY = "^(cash|check|mobile_money|card|bank_transfer|bange_wallet)$"


class PaymentPlanCreateRequest(BaseModel):
    installments_count: int = Field(..., ge=2, le=12)
    processing_mode: str = Field(..., pattern="^(per_line|consolidated)$")
    obligation_ids: Optional[List[UUID]] = Field(
        None, description="Subset of payable obligations (default: all; Mode B requires all)",
    )


class InstallmentPayRequest(BaseModel):
    payment_method: str = Field(..., pattern=MANUAL_OR_GATEWAY)
    phone_number: Optional[str] = Field(None, max_length=20)
    provider_code: Optional[str] = Field(None, pattern=r"^[A-Z][A-Z0-9_]{1,29}$")


def _user_id(current_user) -> UUID:
    return UUID(str(
        current_user.id if hasattr(current_user, "id") else current_user.get("sub")
    ))


def _fail(exc: ValueError) -> HTTPException:
    parts = str(exc).split(":")
    code = parts[0]
    detail: Dict[str, Any] = _error_detail(code)
    if code in ("INSTALLMENT_WINDOW_EXCEEDED", "INVALID_INSTALLMENTS_COUNT") and len(parts) > 1:
        detail["max_installments"] = int(parts[1])
    return HTTPException(status_code=_error_status(code), detail=detail)


async def _assert_member(db, license_id: UUID, user_id: UUID) -> None:
    """Owner or active company member; unknown licence and stranger → same 404."""
    ok = await db.fetchval("""
        SELECT 1 FROM commercial_licenses cl
        JOIN user_company_roles ucr ON ucr.company_id = cl.company_id
        WHERE cl.id = $1 AND ucr.user_id = $2 AND ucr.is_active = true
    """, license_id, user_id)
    if not ok:
        raise HTTPException(status_code=404, detail=_error_detail("LICENSE_NOT_FOUND"))


async def _can_manage(current_user, permission_service) -> bool:
    """Privileged cancellation (after a paid tranche) is reserved to GLOBAL
    admins: `fiscal_service.manage_bundles` alone is held by scoped roles,
    which must not cancel licences of other entities (only users.role
    'admin' has global scope — same rule as the analyst scope, phase B)."""
    role = getattr(current_user, "role", None)
    if str(getattr(role, "value", role) or "").lower() != "admin":
        return False
    try:
        return await permission_service.has_permission(
            str(current_user.id), "fiscal_service.manage_bundles", user=current_user,
        )
    except Exception as e:  # fail closed
        logger.warning("Permission check failed for plan cancellation: %s", e)
        return False


@router.get("/{license_id}/payment-options")
async def get_payment_options(
    license_id: UUID = Path(...),
    current_user=Depends(get_current_user),
    db=Depends(get_database),
):
    """Payable obligations (remaining due, beneficiary), collector and instalment options."""
    await _assert_member(db, license_id, _user_id(current_user))
    try:
        return await LicencePaymentService.payment_options(db, license_id)
    except ValueError as e:
        raise _fail(e)


@router.post(
    "/{license_id}/payment-plans",
    status_code=201,
    dependencies=[rate_limit_dep(
        endpoint="licence_plan_create", user_max=5, user_window=60, ip_max=20, ip_window=60,
    )],
)
async def create_payment_plan(
    body: PaymentPlanCreateRequest,
    license_id: UUID = Path(...),
    current_user=Depends(get_current_user),
    db=Depends(get_database),
):
    user_id = _user_id(current_user)
    await _assert_member(db, license_id, user_id)
    try:
        async with db.transaction():
            return await LicencePaymentService.create_plan(
                db, license_id, user_id, body.installments_count,
                body.processing_mode, body.obligation_ids,
            )
    except ValueError as e:
        raise _fail(e)


@router.get("/{license_id}/payment-plans/active")
async def get_active_payment_plan(
    license_id: UUID = Path(...),
    current_user=Depends(get_current_user),
    db=Depends(get_database),
):
    """Active plan with its tranches, or {"plan": null}."""
    await _assert_member(db, license_id, _user_id(current_user))
    return {"plan": await LicencePaymentService.get_active_plan(db, license_id)}


@router.post(
    "/{license_id}/payment-plans/{plan_id}/installments/{seq}/pay",
    dependencies=[rate_limit_dep(
        endpoint="licence_installment_pay", user_max=10, user_window=60, ip_max=30, ip_window=60,
    )],
)
async def pay_installment(
    body: InstallmentPayRequest,
    license_id: UUID = Path(...),
    plan_id: UUID = Path(...),
    seq: int = Path(..., ge=1, le=12),
    current_user=Depends(get_current_user),
    db=Depends(get_database),
):
    """Pay ONE tranche — same response shape as POST /bundle-workflow/initiate-payment."""
    user_id = _user_id(current_user)
    await _assert_member(db, license_id, user_id)
    if body.phone_number and not normalize_gq_phone(body.phone_number):
        raise HTTPException(status_code=422, detail=_error_detail("PHONE_INVALID"))
    try:
        async with db.transaction():
            return await LicencePaymentService.pay_installment(
                db, license_id, plan_id, seq, user_id,
                body.payment_method, body.phone_number, provider_code=body.provider_code,
            )
    except ValueError as e:
        raise _fail(e)


@router.delete("/{license_id}/payment-plans/{plan_id}")
async def cancel_payment_plan(
    license_id: UUID = Path(...),
    plan_id: UUID = Path(...),
    reason: Optional[str] = Query(None, max_length=500),
    current_user=Depends(get_current_user),
    db=Depends(get_database),
    permission_service=Depends(get_permission_service),
):
    """Citizen: before the first paid tranche. Supervisor/admin: any time."""
    user_id = _user_id(current_user)
    privileged = await _can_manage(current_user, permission_service)
    if not privileged:
        await _assert_member(db, license_id, user_id)
    try:
        async with db.transaction():
            plan = await LicencePaymentService.cancel_plan(
                db, license_id, plan_id, user_id, privileged, reason,
            )
    except ValueError as e:
        raise _fail(e)
    return {"plan": plan}
