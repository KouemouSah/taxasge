"""
Cash sessions API (phase E2) — the agent's drawer.

  GET  /treasury/cash/sessions/current        own drawers + block status
  POST /treasury/cash/sessions/open           explicit opening (optional float)
  POST /treasury/cash/sessions/close          end of day → awaits remittance
  POST /treasury/cash/blocks/{agent_id}/lift  supervisor lifts a remittance block

Remittance, count and booking (phase E3), arqueo (phase E4):

  POST /treasury/cash/sessions/{id}/remit     agent hands over (declared billetage)
  GET  /treasury/cash/sessions/{id}/remit-qr  signed QR the supervisor scans
  GET  /treasury/cash/remittances             supervisor queue (keyset, scope)
  POST /treasury/cash/remittances/lookup      load a drawer from its QR
  GET  /treasury/cash/sessions/{id}           detail (agent or supervisor in scope)
  POST /treasury/cash/sessions/{id}/count     supervisor count / recount
  POST /treasury/cash/sessions/{id}/resolve   accept a discrepancy (justified)
  GET  /treasury/cash/sessions/{id}/arqueo.pdf  count report of a booked drawer

Sessions are also opened automatically at the first cash payment validated
at the counter or collected in the field (same transaction as the payment).
"""

import logging
from datetime import date
from decimal import Decimal
from typing import Dict, List, Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, Field

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.inspections.services.field_scope import to_http, user_lang
from app.modules.payments.services.cash_remittance_service import (
    CashNotFoundError,
    CashRemittanceService,
)
from app.modules.payments.services.cash_session_service import (
    CashSessionService,
    serialize,
)
from app.modules.payments.services.cash_stats_service import (
    CashStatsService,
    no_scope,
    supervisor_scope,
)
from app.modules.permissions.middleware.permission_middleware import (
    permission_required,
)
from app.modules.permissions.services.permission_service import get_permission_service
from app.modules.users.models.user import UserResponse

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/treasury/cash", tags=["treasury-cash"])

Kind = Literal["counter", "field"]


class OpenSessionRequest(BaseModel):
    kind: Kind = "counter"
    opening_float: Optional[Decimal] = Field(None, ge=0, le=Decimal("100000000"))


class CloseSessionRequest(BaseModel):
    kind: Kind = "counter"
    notes: Optional[str] = Field(None, max_length=1000)


class LiftBlockRequest(BaseModel):
    kind: Kind = "counter"
    reason: str = Field(..., min_length=10, max_length=1000)
    hours: Optional[float] = Field(None, gt=0, le=24)


@router.get("/sessions/current")
async def current_session(
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_session.manage")),
):
    try:
        return await CashSessionService.current(db, UUID(str(current_user.id)))
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/sessions/open", status_code=201)
async def open_session(
    body: OpenSessionRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", max_length=64),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_session.manage")),
):
    try:
        row = await CashSessionService.open_session(
            db, UUID(str(current_user.id)), body.kind,
            opening_float=body.opening_float, client_key=idempotency_key,
        )
        return {"session": serialize(row)}
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/sessions/close")
async def close_session(
    body: CloseSessionRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_session.manage")),
):
    try:
        row = await CashSessionService.close_session(
            db, UUID(str(current_user.id)), body.kind, body.notes,
        )
        return {"session": serialize(row)}
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/blocks/{agent_id}/lift")
async def lift_block(
    agent_id: UUID,
    body: LiftBlockRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_remittance.validate")),
):
    try:
        return await CashSessionService.lift_block(
            db, UUID(str(current_user.id)), agent_id, body.kind,
            body.reason, body.hours,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


# --------------------------------------------------------------------- E3
_MONEY = Field(Decimal("0"), ge=0, le=Decimal("100000000000"))


class Billetage(BaseModel):
    """Pieces per denomination, e.g. {"notes": {"10000": 3}, "coins": {"500": 2}}.

    Notes and coins are apart (500 exists as both). Denominations are
    checked against CASH_DENOMINATIONS_XAF."""
    notes: Dict[str, int] = Field(default_factory=dict)
    coins: Dict[str, int] = Field(default_factory=dict)


class RemitRequest(BaseModel):
    billetage: Billetage
    check_count: int = Field(0, ge=0, le=10000)
    check_total: Decimal = _MONEY
    notes: Optional[str] = Field(None, max_length=1000)


class CountRequest(BaseModel):
    billetage: Billetage
    check_count: int = Field(0, ge=0, le=10000)
    check_total: Decimal = _MONEY
    justification: Optional[str] = Field(None, max_length=2000)


class ResolveRequest(BaseModel):
    justification: str = Field(..., min_length=10, max_length=2000)


class LookupRequest(BaseModel):
    payload: str = Field(..., min_length=10, max_length=120)


async def _may_supervise(current_user, permission_service) -> bool:
    for perm in ("cash_remittance.validate", "cash_report.view"):
        try:
            if await permission_service.has_permission(
                str(current_user.id), perm, user=current_user,
            ):
                return True
        except Exception as e:  # fail closed
            logger.warning("Permission check %s failed: %s", perm, e)
    return False


async def _issue_field_receipts(db, payment_ids: List[str]) -> None:
    """REC receipts of field payments completed by a booking — after commit
    (slow PDF/storage I/O), a failure never undoes the booking."""
    if not payment_ids:
        return
    from app.modules.payments.services.receipt_service import receipt_service
    for pid in payment_ids:
        try:
            profile = await db.fetchval(
                "SELECT validated_by_agent_id FROM service_payments WHERE id = $1", UUID(pid),
            )
            await receipt_service.issue_receipt_for_validated_payment(
                db, pid, str(profile) if profile else None,
            )
        except Exception as e:
            logger.error("Receipt issuance failed for field payment %s: %s", pid, e)


async def _after_count(db, session_id: UUID, result: Dict) -> None:
    if result.get("replayed"):
        return
    if result.get("booked"):
        await _issue_field_receipts(db, result.get("field_payment_ids") or [])
        await CashRemittanceService.publish(db, "CASH_SESSION_BOOKED", session_id, ["agent"])
    elif result.get("first_discrepancy", True):
        await CashRemittanceService.publish(
            db, "CASH_VARIANCE_DETECTED", session_id, ["agent", "escalation"],
        )


@router.post("/sessions/{session_id}/remit")
async def remit_session(
    session_id: UUID,
    body: RemitRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", max_length=64),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_session.manage")),
):
    try:
        result = await CashRemittanceService.remit(
            db, UUID(str(current_user.id)), session_id,
            denominations=body.billetage.model_dump(), check_count=body.check_count,
            check_total=body.check_total, client_key=idempotency_key, notes=body.notes,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    if not result["replayed"]:
        await CashRemittanceService.publish(db, "CASH_SESSION_REMITTED", session_id, ["site"])
    return result


@router.get("/sessions/{session_id}/remit-qr")
async def remit_qr(
    session_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_session.manage")),
):
    try:
        return await CashRemittanceService.remit_qr(db, UUID(str(current_user.id)), session_id)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.get("/remittances")
async def remittance_queue(
    status: Optional[List[str]] = Query(None),
    kind: Optional[Kind] = Query(None),
    site: Optional[UUID] = Query(None),
    cursor: Optional[str] = Query(None, max_length=100),
    limit: int = Query(50, ge=1, le=200),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_remittance.validate")),
):
    try:
        return await CashRemittanceService.queue(
            db, UUID(str(current_user.id)), statuses=status, kind=kind,
            site=site, cursor=cursor, limit=limit,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/remittances/lookup")
async def remittance_lookup(
    body: LookupRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_remittance.validate")),
):
    try:
        return await CashRemittanceService.lookup(db, UUID(str(current_user.id)), body.payload)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.get("/sessions/{session_id}")
async def session_detail(
    session_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    permission_service=Depends(get_permission_service),
):
    """Own drawer, or a drawer in the supervisor's scope (same 404 otherwise)."""
    try:
        return await CashRemittanceService.get_session(
            db, UUID(str(current_user.id)), session_id,
            may_supervise=await _may_supervise(current_user, permission_service),
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/sessions/{session_id}/count")
async def count_session(
    session_id: UUID,
    body: CountRequest,
    idempotency_key: Optional[str] = Header(None, alias="Idempotency-Key", max_length=64),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_remittance.validate")),
):
    try:
        result = await CashRemittanceService.count(
            db, UUID(str(current_user.id)), session_id,
            denominations=body.billetage.model_dump(), check_count=body.check_count,
            check_total=body.check_total, justification=body.justification,
            client_key=idempotency_key,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    await _after_count(db, session_id, result)
    result.pop("first_discrepancy", None)
    return result


@router.post("/sessions/{session_id}/resolve")
async def resolve_session(
    session_id: UUID,
    body: ResolveRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("cash_remittance.validate")),
):
    try:
        result = await CashRemittanceService.resolve(
            db, UUID(str(current_user.id)), session_id, body.justification,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    await _after_count(db, session_id, result)
    return result


@router.get("/sessions/{session_id}/arqueo.pdf")
async def arqueo_pdf(
    session_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    permission_service=Depends(get_permission_service),
):
    """Count report of a BOOKED drawer (agent or supervisor in scope)."""
    from app.modules.payments.services.cash_arqueo_service import (
        generate_arqueo_pdf,
        load_arqueo_data,
    )
    lang = user_lang(current_user)
    try:
        detail = await CashRemittanceService.get_session(
            db, UUID(str(current_user.id)), session_id,
            may_supervise=await _may_supervise(current_user, permission_service),
        )
        if detail["status"] != "booked":
            raise CashNotFoundError("CASH_ARQUEO_NOT_READY")
    except ValueError as e:
        raise to_http(e, lang)
    data = await load_arqueo_data(db, session_id)
    pdf = generate_arqueo_pdf(data, lang)
    return Response(
        content=pdf, media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="arqueo-{detail["session_number"]}.pdf"',
            "Cache-Control": "private, no-store",
        },
    )


# ---------------------------------------------------------------- stats (E5)

async def _has_global_cash_view(current_user, permission_service, db) -> bool:
    """Global figures: admin/super_admin, or treasury.view_all holders."""
    if await CashRemittanceService.is_global(db, UUID(str(current_user.id))):
        return True
    try:
        return bool(await permission_service.has_permission(
            str(current_user.id), "treasury.view_all", user=current_user,
        ))
    except Exception as e:  # fail closed → supervisor scope
        logger.warning("Permission check treasury.view_all failed: %s", e)
        return False


@router.get("/stats")
async def cash_stats(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    site_id: Optional[UUID] = Query(None),
    entity_code: Optional[str] = Query(None, max_length=50),
    kind: Optional[Kind] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    permission_service=Depends(get_permission_service),
    _: None = Depends(permission_required("cash_report.view")),
):
    """Cash module statistics: period figures (business_date in [from, to],
    default last 30 days) + live risk (unremitted cash, blocked agents).
    Scope: global for admins / treasury.view_all, otherwise the sessions of
    the supervisor's entity and site (same rule as the remittance queue)."""
    scope_fn = (
        no_scope if await _has_global_cash_view(current_user, permission_service, db)
        else supervisor_scope(UUID(str(current_user.id)))
    )
    try:
        return await CashStatsService.stats(
            db, scope_fn=scope_fn, date_from=date_from, date_to=date_to,
            site_id=site_id, entity_code=entity_code, kind=kind,
        )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
