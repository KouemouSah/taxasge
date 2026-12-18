"""
Payment Routes - BANGE Mobile Payment API

Endpoints pour paiements mobiles intégrés avec BANGE:
- CRUD payments (polymorphe: tax_declarations OU fiscal_services)
- Payment plans (échéanciers)
- BANGE integration
- Idempotency support (prevent double-click)
"""

from fastapi import APIRouter, HTTPException, Depends, status, Query, Response
from fastapi.security import HTTPBearer
from typing import Dict, Any
from uuid import UUID
from loguru import logger

from app.core.ids import same_id

from app.modules.payments.models import (
    PaymentCreate,
    PaymentUpdate,
    PaymentResponse,
    PaymentListResponse,
    PaymentPlanCreate,
    PaymentPlanResponse,
)
from app.modules.payments.repositories import PaymentRepository
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.permissions.middleware.permission_middleware import permission_required
from app.modules.permissions.services.permission_service import create_permission_service
from app.database.connection import get_database

router = APIRouter(tags=["Payments"])
security = HTTPBearer()
repository = PaymentRepository()


@router.post("", response_model=PaymentResponse, status_code=status.HTTP_201_CREATED)
async def create_payment(
    payment: PaymentCreate,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
):
    """
    Create payment (idempotent)

    Polymorphic: Must provide EITHER tax_declaration_id OR fiscal_service_id (XOR)
    """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")

    # Verify user_id matches
    if payment.user_id != user_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="User ID mismatch")

    # Check idempotency (prevent double-click duplicates). The key is unique
    # across ALL users: replaying someone else's key must not hand back their
    # payment (IDOR) — it is a conflict.
    existing = await repository.get_by_idempotency_key(db, payment.idempotency_key)
    if existing and not same_id(existing.get("user_id"), user_id):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Idempotency key already used")
    if existing:
        logger.info(f"Idempotency key {payment.idempotency_key} already used, returning existing payment")
        return PaymentResponse(**existing)

    # Validate polymorphic constraint (XOR)
    if payment.tax_declaration_id and payment.fiscal_service_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot set both tax_declaration_id and fiscal_service_id"
        )
    if not payment.tax_declaration_id and not payment.fiscal_service_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Must set either tax_declaration_id or fiscal_service_id"
        )

    result = await repository.create(db, payment)
    logger.info(f"User {user_id} created payment {result['id']}")
    return PaymentResponse(**result)


@router.get("/{payment_id}", response_model=PaymentResponse)
async def get_payment(
    payment_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
):
    """Get payment by ID"""
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")

    payment = await repository.get_by_id(db, payment_id)
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    # Check ownership
    if not same_id(payment["user_id"], user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your payment")

    return PaymentResponse(**payment)


@router.get(
    "/{payment_id}/slip",
    summary="Download the manual payment slip (payer only)",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def download_payment_slip(
    payment_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
):
    """PDF slip the payer presents at the office for a cash/check payment.

    Owner only: an unknown id and someone else's payment answer the same 404
    (ids cannot be probed). Only while the payment awaits agent validation —
    afterwards the official receipt replaces it (409).
    """
    from app.core.cache import check_rate_limit
    from app.modules.payments.services.payment_slip_service import (
        generate_slip_pdf,
        load_slip_data,
    )

    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")
    allowed, _ = await check_rate_limit(str(user_id), "/payments/slip", 20, 3600)
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many requests")

    try:
        UUID(str(payment_id))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    data = await load_slip_data(db, payment_id)
    if not data or not same_id(data["user_id"], user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
    if data["workflow_status"] != "pending_agent_review":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The slip is only available while the payment awaits validation; use the receipt instead",
        )

    pdf = generate_slip_pdf(dict(data))
    filename = f"comprobante-{data['payment_reference']}.pdf"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get(
    "/batch/{batch_id}/slip",
    summary="Download the batch payment slip (submitter only)",
    response_class=Response,
    responses={200: {"content": {"application/pdf": {}}}},
)
async def download_batch_payment_slip(
    batch_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
):
    """ONE slip for a batch paid in cash/check (phase D).

    Submitter only, same 404 for an unknown and a foreign batch; only while at
    least one payment of the batch awaits validation (409 afterwards). The QR
    carries the batch reference so the agent lookup opens the whole batch.
    """
    from app.core.cache import check_rate_limit
    from app.modules.payments.services.payment_slip_service import (
        batch_slip_owner_id,
        generate_batch_slip_pdf,
        load_batch_slip_data,
    )

    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")
    allowed, _ = await check_rate_limit(str(user_id), "/payments/slip", 20, 3600)
    if not allowed:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Too many requests")

    try:
        UUID(str(batch_id))
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Batch not found")

    data = await load_batch_slip_data(db, batch_id)
    if not data or not same_id(batch_slip_owner_id(data), user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Batch not found")
    if not data["items"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No payment of this batch awaits validation; use the receipts instead",
        )

    pdf = generate_batch_slip_pdf(data)
    filename = f"comprobante-lote-{data['reference']}.pdf"
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("", response_model=PaymentListResponse)
async def list_payments(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
):
    """List user payments"""
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")
    offset = (page - 1) * page_size

    payments, total = await repository.list_by_user(db, user_id, page_size, offset)
    return PaymentListResponse(
        payments=[PaymentResponse(**p) for p in payments],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.put("/{payment_id}", response_model=PaymentResponse)
async def update_payment(
    payment_id: str,
    update_data: PaymentUpdate,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
):
    """
    Update payment status (back-office only).

    Every PaymentUpdate field (status, bank_reference, paid_at) is payment
    state: letting the payer set it would let a citizen mark their own payment
    as completed. Requires ``payment.update`` — owners included.
    """
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")

    perm_service = create_permission_service(db)
    if not await perm_service.has_permission(str(user_id), "payment.update"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    payment = await repository.get_by_id(db, payment_id)
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    updated = await repository.update(db, payment_id, update_data)
    logger.info(f"Payment {payment_id} updated by {user_id}")
    return PaymentResponse(**updated)


# ========== PAYMENT PLANS ==========

@router.post("/{payment_id}/plan", response_model=PaymentPlanResponse, status_code=status.HTTP_201_CREATED)
async def create_payment_plan(
    payment_id: str,
    plan: PaymentPlanCreate,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
):
    """Create payment plan (échéancier) for a payment"""
    user_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")

    # Verify payment ownership
    payment = await repository.get_by_id(db, payment_id)
    if not payment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

    if not same_id(payment["user_id"], user_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your payment")

    # Ensure payment_id matches
    plan.payment_id = payment_id

    result = await repository.create_payment_plan(db, plan)
    logger.info(f"User {user_id} created payment plan {result['id']} for payment {payment_id}")
    return PaymentPlanResponse(**result)


@router.get("/plans/{plan_id}", response_model=PaymentPlanResponse)
async def get_payment_plan(
    plan_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
):
    """Get payment plan with installments"""
    plan = await repository.get_payment_plan(db, plan_id)
    if not plan:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment plan not found")

    # Get payment to check ownership
    payment = await repository.get_by_id(db, plan["payment_id"])
    owner_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")
    if not payment or not same_id(payment["user_id"], owner_id):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not your payment plan")

    return PaymentPlanResponse(**plan)
