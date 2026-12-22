"""
Bank deposits of counted cash and bank statement reconciliation (phase F4).

Deposits (entity scope; treasury reconcilers see every entity):
GET   /treasury/bank/deposits/summary              KPI band
GET   /treasury/bank/deposits/eligible-sessions    booked sessions not in a deposit
GET   /treasury/bank/deposits/accounts?entity=     destination accounts (masked)
GET   /treasury/bank/deposits                      list (status, q, paging)
POST  /treasury/bank/deposits                      prepare            [prepare_deposit]
GET   /treasury/bank/deposits/{id}                 detail + sessions + history
POST  /treasury/bank/deposits/{id}/send            prepared → in_transit + slip scan [prepare_deposit]
POST  /treasury/bank/deposits/{id}/confirm         manual confirmation (third person) [reconcile]
POST  /treasury/bank/deposits/{id}/resolve         discrepancy → confirmed (third person) [reconcile]
POST  /treasury/bank/deposits/{id}/cancel          prepared|in_transit → cancelled
GET   /treasury/bank/deposits/{id}/slip            short-lived URL of the scanned slip
GET   /treasury/bank/deposits/{id}/slip-pdf        internal deposit slip (PDF)

Statements / reconciliation [treasury.reconcile; import: treasury.import_statement]:
GET   /treasury/bank/reconciliation/summary
GET   /treasury/bank/accounts                      collection accounts + last statement
POST  /treasury/bank/statements/import             MT940 / CAMT.053 file
GET   /treasury/bank/statements                    list
GET   /treasury/bank/statement-lines               queue (status, account, direction, q, paging)
GET   /treasury/bank/statement-lines/{id}/candidates
POST  /treasury/bank/statement-lines/{id}/match    link to a deposit / gateway notification / reversement
POST  /treasury/bank/statement-lines/{id}/status   ignored | disputed (justified)
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.payments.services import treasury_common as tc
from app.modules.payments.services.bank_reconciliation_service import (
    MAX_FILE_BYTES,
    BankReconciliationService,
    ReconciliationError,
)
from app.modules.payments.services.bank_reconciliation_service import (
    resolve_access as resolve_reco_access,
)
from app.modules.payments.services.deposit_service import (
    DepositError,
    DepositService,
)
from app.modules.payments.services.deposit_service import (
    resolve_access as resolve_deposit_access,
)
from app.modules.permissions.middleware.permission_middleware import permission_required
from app.modules.users.models.user import UserResponse

router = APIRouter(prefix="/treasury/bank", tags=["treasury-bank"])

_STATUS = {
    "FORBIDDEN": status.HTTP_403_FORBIDDEN,
    "FOUR_EYES": status.HTTP_409_CONFLICT,
    "INVALID_STATUS": status.HTTP_409_CONFLICT,
    "SESSION_NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "SESSION_NOT_BOOKED": status.HTTP_409_CONFLICT,
    "SESSION_ALREADY_IN_DEPOSIT": status.HTTP_409_CONFLICT,
    "SESSIONS_OF_SEVERAL_ENTITIES": status.HTTP_409_CONFLICT,
    "NOTHING_TO_DEPOSIT": status.HTTP_409_CONFLICT,
    "MOCK_ACCOUNT_IN_PRODUCTION": status.HTTP_409_CONFLICT,
    "STATEMENT_ALREADY_IMPORTED": status.HTTP_409_CONFLICT,
    "LINES_ALREADY_IMPORTED": status.HTTP_409_CONFLICT,
    "LINE_NOT_UNMATCHED": status.HTTP_409_CONFLICT,
    "TARGET_ALREADY_MATCHED": status.HTTP_409_CONFLICT,
    "ACCOUNT_UNKNOWN": status.HTTP_422_UNPROCESSABLE_ENTITY,
    "NO_SLIP": status.HTTP_404_NOT_FOUND,
    "DOCUMENT_TOO_LARGE": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    "FILE_TOO_LARGE": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
    "STORAGE_UNAVAILABLE": status.HTTP_503_SERVICE_UNAVAILABLE,
    "DOCUMENT_GENERATION_FAILED": status.HTTP_500_INTERNAL_SERVER_ERROR,
}


def _http(e: Exception) -> HTTPException:
    if isinstance(e, LookupError):
        code = str(e).strip("'") or "NOT_FOUND"
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=code)
    code = str(e)
    return HTTPException(status_code=_STATUS.get(code, status.HTTP_422_UNPROCESSABLE_ENTITY), detail=code)


def _lang(user: UserResponse) -> str:
    return (getattr(user, "preferred_language", None) or "es")[:2]


# ---------------------------------------------------------------- models

class DepositCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_ids: list[UUID] = Field(..., min_length=1, max_length=200)
    destination_account_id: UUID
    carried_by: Optional[UUID] = None
    notes: Optional[str] = Field(None, max_length=1000)


class ManualConfirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount: Decimal = Field(..., gt=0, max_digits=15, decimal_places=2)
    note: str = Field(..., min_length=10, max_length=1000)


class Justification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(..., min_length=10, max_length=1000)


class LineMatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    match_type: Literal["deposit", "gateway", "reversement"]
    target_id: UUID
    note: str = Field(..., min_length=10, max_length=1000)


class LineStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["ignored", "disputed"]
    note: str = Field(..., min_length=10, max_length=1000)


# ---------------------------------------------------------------- deposits

@router.get("/deposits/summary")
async def deposits_summary(current_user: UserResponse = Depends(get_current_user),
                           db=Depends(get_database)):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return await DepositService.summary(db, entity=access.entity_filter())
    except DepositError as e:
        raise _http(e)


@router.get("/deposits/eligible-sessions")
async def eligible_sessions(current_user: UserResponse = Depends(get_current_user),
                            db=Depends(get_database)):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return {"items": await DepositService.eligible_sessions(db, entity=access.entity_filter())}
    except DepositError as e:
        raise _http(e)


@router.get("/deposits/accounts")
async def deposit_accounts(entity: str = Query(..., min_length=2, max_length=50, pattern=r"^[A-Za-z_]+$"),
                           current_user: UserResponse = Depends(get_current_user),
                           db=Depends(get_database)):
    access = await resolve_deposit_access(db, current_user.id)
    if not access.can_read(entity):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ENTITY_NOT_FOUND")
    return {"items": await DepositService.destination_accounts(db, entity)}


@router.get("/deposits/carriers")
async def deposit_carriers(entity: str = Query(..., min_length=2, max_length=50, pattern=r"^[A-Za-z_]+$"),
                           current_user: UserResponse = Depends(get_current_user),
                           db=Depends(get_database),
                           _: None = Depends(permission_required("treasury.prepare_deposit"))):
    access = await resolve_deposit_access(db, current_user.id)
    if not access.can_read(entity):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="ENTITY_NOT_FOUND")
    return {"items": await DepositService.carriers(db, entity)}


@router.get("/deposits")
async def list_deposits(
    status_filter: Optional[str] = Query(None, alias="status", max_length=12),
    q: Optional[str] = Query(None, max_length=60),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return await DepositService.list(db, entity=access.entity_filter(), status=status_filter,
                                         q=q, limit=limit, offset=offset)
    except DepositError as e:
        raise _http(e)


@router.post("/deposits", status_code=status.HTTP_201_CREATED)
async def create_deposit(body: DepositCreate,
                         current_user: UserResponse = Depends(get_current_user),
                         db=Depends(get_database),
                         _: None = Depends(permission_required("treasury.prepare_deposit"))):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return await DepositService.create(
            db, access, session_ids=body.session_ids, destination_account_id=body.destination_account_id,
            carried_by=body.carried_by, notes=body.notes)
    except (LookupError, DepositError) as e:
        raise _http(e)


@router.get("/deposits/{deposit_id}")
async def deposit_detail(deposit_id: UUID, current_user: UserResponse = Depends(get_current_user),
                         db=Depends(get_database)):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return await DepositService.detail(db, deposit_id, access)
    except (LookupError, DepositError) as e:
        raise _http(e)


@router.post("/deposits/{deposit_id}/send")
async def send_deposit(
    deposit_id: UUID,
    slip_number: str = Form(..., min_length=3, max_length=64),
    slip_date: date = Form(...),
    slip: UploadFile = File(...),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.prepare_deposit")),
):
    access = await resolve_deposit_access(db, current_user.id)
    content = await slip.read(tc.MAX_DOCUMENT_BYTES + 1)
    try:
        return await DepositService.send(db, deposit_id, access, slip_number=slip_number,
                                         slip_date=slip_date, slip=content,
                                         slip_filename=slip.filename or "slip")
    except (LookupError, DepositError) as e:
        raise _http(e)


@router.post("/deposits/{deposit_id}/confirm")
async def confirm_deposit(deposit_id: UUID, body: ManualConfirm,
                          current_user: UserResponse = Depends(get_current_user),
                          db=Depends(get_database),
                          _: None = Depends(permission_required("treasury.reconcile"))):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return await DepositService.confirm_manual(db, deposit_id, access, amount=body.amount,
                                                   note=body.note)
    except (LookupError, DepositError) as e:
        raise _http(e)


@router.post("/deposits/{deposit_id}/resolve")
async def resolve_deposit(deposit_id: UUID, body: Justification,
                          current_user: UserResponse = Depends(get_current_user),
                          db=Depends(get_database),
                          _: None = Depends(permission_required("treasury.reconcile"))):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return await DepositService.resolve(db, deposit_id, access, body.note)
    except (LookupError, DepositError) as e:
        raise _http(e)


@router.post("/deposits/{deposit_id}/cancel")
async def cancel_deposit(deposit_id: UUID, body: Justification,
                         current_user: UserResponse = Depends(get_current_user),
                         db=Depends(get_database)):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return await DepositService.cancel(db, deposit_id, access, body.note)
    except (LookupError, DepositError) as e:
        raise _http(e)


@router.get("/deposits/{deposit_id}/slip")
async def deposit_slip(deposit_id: UUID, current_user: UserResponse = Depends(get_current_user),
                       db=Depends(get_database)):
    access = await resolve_deposit_access(db, current_user.id)
    try:
        return {"url": await DepositService.slip_url(db, deposit_id, access), "expires_in": 900}
    except (LookupError, DepositError) as e:
        raise _http(e)


@router.get("/deposits/{deposit_id}/slip-pdf")
async def deposit_slip_pdf(deposit_id: UUID, current_user: UserResponse = Depends(get_current_user),
                           db=Depends(get_database)):
    from app.modules.payments.services.deposit_documents import deposit_slip_pdf as render

    access = await resolve_deposit_access(db, current_user.id)
    row = await db.fetchrow("SELECT entity_code, reference FROM bank_deposits WHERE id = $1", deposit_id)
    if not row or not access.can_read(row["entity_code"]):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="DEPOSIT_NOT_FOUND")
    try:
        pdf = await render(db, deposit_id, _lang(current_user), production=tc.is_production())
    except (LookupError, DepositError) as e:
        raise _http(e)
    return Response(content=pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="{row["reference"]}.pdf"',
        "Cache-Control": "no-store"})


# ---------------------------------------------------------------- reconciliation

@router.get("/reconciliation/summary")
async def reconciliation_summary(current_user: UserResponse = Depends(get_current_user),
                                 db=Depends(get_database),
                                 _: None = Depends(permission_required("treasury.reconcile"))):
    access = await resolve_reco_access(db, current_user.id)
    out = await BankReconciliationService.summary(db)
    out["can_import"] = access.can_import
    return out


@router.get("/accounts")
async def bank_accounts(current_user: UserResponse = Depends(get_current_user),
                        db=Depends(get_database),
                        _: None = Depends(permission_required("treasury.reconcile"))):
    return {"items": await BankReconciliationService.accounts(db)}


@router.post("/statements/import", status_code=status.HTTP_201_CREATED)
async def import_statement(file: UploadFile = File(...),
                           current_user: UserResponse = Depends(get_current_user),
                           db=Depends(get_database),
                           _: None = Depends(permission_required("treasury.import_statement"))):
    access = await resolve_reco_access(db, current_user.id)
    content = await file.read(MAX_FILE_BYTES + 1)
    try:
        return await BankReconciliationService.import_file(
            db, access, content=content, filename=file.filename or "statement")
    except (LookupError, ReconciliationError) as e:
        raise _http(e)


@router.get("/statements")
async def list_statements(account_id: Optional[UUID] = None,
                          limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
                          current_user: UserResponse = Depends(get_current_user),
                          db=Depends(get_database),
                          _: None = Depends(permission_required("treasury.reconcile"))):
    return await BankReconciliationService.list_statements(db, account_id=account_id,
                                                           limit=limit, offset=offset)


@router.get("/statement-lines")
async def list_lines(
    status_filter: Optional[str] = Query("unmatched", alias="status", max_length=10),
    account_id: Optional[UUID] = None,
    direction: Optional[str] = Query(None, max_length=6),
    q: Optional[str] = Query(None, max_length=60),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.reconcile")),
):
    try:
        return await BankReconciliationService.list_lines(
            db, status=status_filter or None, account_id=account_id, direction=direction, q=q,
            limit=limit, offset=offset)
    except ReconciliationError as e:
        raise _http(e)


@router.get("/statement-lines/{line_id}/candidates")
async def line_candidates(line_id: UUID, current_user: UserResponse = Depends(get_current_user),
                          db=Depends(get_database),
                          _: None = Depends(permission_required("treasury.reconcile"))):
    try:
        return await BankReconciliationService.candidates(db, line_id)
    except (LookupError, ReconciliationError) as e:
        raise _http(e)


@router.post("/statement-lines/{line_id}/match")
async def match_line(line_id: UUID, body: LineMatch,
                     current_user: UserResponse = Depends(get_current_user),
                     db=Depends(get_database),
                     _: None = Depends(permission_required("treasury.reconcile"))):
    access = await resolve_reco_access(db, current_user.id)
    try:
        return await BankReconciliationService.match(db, line_id, access, match_type=body.match_type,
                                                     target_id=body.target_id, note=body.note)
    except (LookupError, ReconciliationError, DepositError) as e:
        raise _http(e)


@router.post("/statement-lines/{line_id}/status")
async def line_status(line_id: UUID, body: LineStatus,
                      current_user: UserResponse = Depends(get_current_user),
                      db=Depends(get_database),
                      _: None = Depends(permission_required("treasury.reconcile"))):
    access = await resolve_reco_access(db, current_user.id)
    try:
        return await BankReconciliationService.set_status(db, line_id, access, status=body.status,
                                                          note=body.note)
    except (LookupError, ReconciliationError) as e:
        raise _http(e)
