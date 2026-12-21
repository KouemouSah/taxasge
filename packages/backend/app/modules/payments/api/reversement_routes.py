"""
Reversements — transfers of collected shares to beneficiary entities (phase F3).

GET   /treasury/reversements/pending                 owed per (debtor, beneficiary)
GET   /treasury/reversements/batches                 list (status filter)
POST  /treasury/reversements/batches                 create a draft          [prepare]
GET   /treasury/reversements/batches/{id}            detail + lines + history
POST  /treasury/reversements/batches/{id}/refresh    rebuild a draft         [prepare]
POST  /treasury/reversements/batches/{id}/submit     draft → submitted       [prepare]
POST  /treasury/reversements/batches/{id}/return     submitted → draft       [approve, four eyes]
POST  /treasury/reversements/batches/{id}/approve    submitted → approved    [approve, four eyes]
POST  /treasury/reversements/batches/{id}/execute    approved → executed     [prepare|approve] + proof
POST  /treasury/reversements/batches/{id}/confirm    executed → confirmed    [beneficiary supervisor|approve]
POST  /treasury/reversements/batches/{id}/cancel     live → cancelled        [prepare|approve]
GET   /treasury/reversements/batches/{id}/proof      short-lived proof URL
GET   /treasury/reversements/batches/{id}/transfer-order   PDF           [treasury]
GET   /treasury/reversements/batches/{id}/statement?format=pdf|xlsx
GET   /treasury/reversements/source-accounts?entity=  debtor accounts (masked) [prepare|approve]
GET   /treasury/reversements/policies                 entity policies     [treasury.manage_settings]
PUT   /treasury/reversements/policies/{entity_code}   set / clear policy  [treasury.manage_settings]

Permissions (migration 363): treasury.prepare_reversement and
treasury.approve_reversement (supervisor_tesoro, super_admin). Supervisors of
a beneficiary or debtor entity read their own batches and confirm receipt;
any other batch answers 404 (no enumeration).
"""

from __future__ import annotations

from datetime import date
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.payments.services.reversement_service import (
    MAX_PROOF_BYTES,
    ReversementError,
    ReversementService,
    proof_url,
    resolve_access,
)
from app.modules.permissions.middleware.permission_middleware import (
    permission_required,
    permission_required_any,
)
from app.modules.users.models.user import UserResponse

router = APIRouter(prefix="/treasury/reversements", tags=["treasury-reversements"])

_STATUS = {
    "FORBIDDEN": status.HTTP_403_FORBIDDEN,
    "ENTITY_NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "INVALID_STATUS": status.HTTP_409_CONFLICT,
    "FOUR_EYES": status.HTTP_409_CONFLICT,
    "BATCH_ALREADY_EXISTS_FOR_PERIOD": status.HTTP_409_CONFLICT,
    "SHARES_ALREADY_IN_BATCH": status.HTTP_409_CONFLICT,
    "SHARES_CHANGED": status.HTTP_409_CONFLICT,
    "NOTHING_TO_TRANSFER": status.HTTP_409_CONFLICT,
    "NEGATIVE_BALANCE": status.HTTP_409_CONFLICT,
    "NO_REVERSEMENT_ACCOUNT": status.HTTP_409_CONFLICT,
    "MOCK_ACCOUNT_IN_PRODUCTION": status.HTTP_409_CONFLICT,
    "BENEFICIARY_NOT_TRANSFER": status.HTTP_409_CONFLICT,
    "TREASURY_IS_STATE_BUDGET": status.HTTP_409_CONFLICT,
    "STORAGE_UNAVAILABLE": status.HTTP_503_SERVICE_UNAVAILABLE,
    "DOCUMENT_GENERATION_FAILED": status.HTTP_500_INTERNAL_SERVER_ERROR,
    "PROOF_TOO_LARGE": status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
}

TREASURY_ACTORS = ("treasury.prepare_reversement", "treasury.approve_reversement")


def _http(e: Exception) -> HTTPException:
    if isinstance(e, LookupError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="REVERSEMENT_NOT_FOUND")
    code = str(e)
    return HTTPException(status_code=_STATUS.get(code, status.HTTP_422_UNPROCESSABLE_ENTITY), detail=code)


def _uid(user: UserResponse) -> UUID:
    return UUID(str(user.id))


def _lang(user: UserResponse) -> str:
    return (getattr(user, "preferred_language", None) or "es")[:2]


async def _readable(db, batch_id: UUID, user: UserResponse):
    access = await resolve_access(db, user.id)
    row = await db.fetchrow(
        "SELECT debtor_entity_code, beneficiary_entity_code, status, proof_file_path "
        "FROM reversement_batches WHERE id = $1", batch_id)
    if not row or not access.can_read(dict(row)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="REVERSEMENT_NOT_FOUND")
    return access, dict(row)


# ---------------------------------------------------------------- models

class BatchCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    debtor_entity_code: str = Field("TESORO", min_length=2, max_length=50, pattern=r"^[A-Za-z_]+$")
    beneficiary_entity_code: str = Field(..., min_length=2, max_length=50, pattern=r"^[A-Za-z_]+$")
    period_start: date
    period_end: date
    notes: Optional[str] = Field(None, max_length=1000)


class Reason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(..., min_length=10, max_length=1000)


class ConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: Optional[str] = Field(None, max_length=1000)


class PolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy: Optional[Literal["transfer", "state_budget"]] = None  # None = inherit
    notes: Optional[str] = Field(None, max_length=1000)


# ---------------------------------------------------------------- reading

@router.get("/pending")
async def pending(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    access = await resolve_access(db, current_user.id)
    try:
        entity = access.entity_filter()
    except ReversementError as e:
        raise _http(e)
    items = await ReversementService.pending(db, entity=entity)
    return {
        "items": items,
        "total_net": sum(i["net"] for i in items),
        "can_prepare": access.can_prepare,
        "can_approve": access.can_approve,
    }


@router.get("/summary")
async def batches_summary(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    access = await resolve_access(db, current_user.id)
    try:
        return await ReversementService.summary(db, entity=access.entity_filter())
    except ReversementError as e:
        raise _http(e)


@router.get("/batches")
async def list_batches(
    status_filter: Optional[str] = Query(None, alias="status", max_length=12),
    beneficiary: Optional[str] = Query(None, max_length=50),
    q: Optional[str] = Query(None, max_length=60),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    access = await resolve_access(db, current_user.id)
    try:
        return await ReversementService.list_batches(
            db, entity=access.entity_filter(), status=status_filter, beneficiary=beneficiary,
            q=q, limit=limit, offset=offset)
    except ReversementError as e:
        raise _http(e)


@router.get("/batches/{batch_id}")
async def batch_detail(
    batch_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    access = await resolve_access(db, current_user.id)
    try:
        return await ReversementService.detail(db, batch_id, access)
    except (LookupError, ReversementError) as e:
        raise _http(e)


@router.get("/batches/{batch_id}/lines")
async def batch_lines(
    batch_id: UUID,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    await _readable(db, batch_id, current_user)
    return await ReversementService.lines(db, batch_id, limit=limit, offset=offset)


# ---------------------------------------------------------------- writing

@router.post("/batches", status_code=status.HTTP_201_CREATED)
async def create_batch(
    body: BatchCreate,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.prepare_reversement")),
):
    try:
        return await ReversementService.create(
            db, debtor=body.debtor_entity_code, beneficiary=body.beneficiary_entity_code,
            period_start=body.period_start, period_end=body.period_end,
            actor=_uid(current_user), origin="manual", notes=body.notes)
    except ReversementError as e:
        raise _http(e)


@router.post("/batches/{batch_id}/refresh")
async def refresh_batch(
    batch_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.prepare_reversement")),
):
    try:
        return await ReversementService.refresh(db, batch_id, _uid(current_user))
    except (LookupError, ReversementError) as e:
        raise _http(e)


@router.post("/batches/{batch_id}/submit")
async def submit_batch(
    batch_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.prepare_reversement")),
):
    try:
        return await ReversementService.submit(db, batch_id, _uid(current_user))
    except (LookupError, ReversementError) as e:
        raise _http(e)


@router.post("/batches/{batch_id}/return")
async def return_batch(
    batch_id: UUID,
    body: Reason,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.approve_reversement")),
):
    try:
        return await ReversementService.send_back(db, batch_id, _uid(current_user), body.reason)
    except (LookupError, ReversementError) as e:
        raise _http(e)


@router.post("/batches/{batch_id}/approve")
async def approve_batch(
    batch_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.approve_reversement")),
):
    try:
        return await ReversementService.approve(db, batch_id, _uid(current_user))
    except (LookupError, ReversementError) as e:
        raise _http(e)


@router.post("/batches/{batch_id}/execute")
async def execute_batch(
    batch_id: UUID,
    transfer_reference: str = Form(..., min_length=4, max_length=100),
    value_date: date = Form(...),
    source_account_id: Optional[UUID] = Form(None),
    proof: UploadFile = File(...),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required_any(*TREASURY_ACTORS)),
):
    content = await proof.read(MAX_PROOF_BYTES + 1)
    try:
        return await ReversementService.execute(
            db, batch_id, _uid(current_user), transfer_reference=transfer_reference,
            value_date=value_date, source_account_id=source_account_id,
            proof=content, proof_filename=proof.filename or "proof")
    except (LookupError, ReversementError) as e:
        raise _http(e)


@router.post("/batches/{batch_id}/confirm")
async def confirm_batch(
    batch_id: UUID,
    body: ConfirmBody,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    access = await resolve_access(db, current_user.id)
    try:
        return await ReversementService.confirm(db, batch_id, access, body.note)
    except (LookupError, ReversementError) as e:
        raise _http(e)


@router.post("/batches/{batch_id}/cancel")
async def cancel_batch(
    batch_id: UUID,
    body: Reason,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required_any(*TREASURY_ACTORS)),
):
    try:
        return await ReversementService.cancel(db, batch_id, _uid(current_user), body.reason)
    except (LookupError, ReversementError) as e:
        raise _http(e)


# ---------------------------------------------------------------- documents

@router.get("/batches/{batch_id}/proof")
async def batch_proof(
    batch_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    _access, row = await _readable(db, batch_id, current_user)
    if not row["proof_file_path"]:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="PROOF_NOT_FOUND")
    url = await proof_url(row["proof_file_path"])
    if not url:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="STORAGE_UNAVAILABLE")
    return {"url": url, "expires_in": 900}


@router.get("/batches/{batch_id}/transfer-order")
async def transfer_order(
    batch_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required_any(*TREASURY_ACTORS)),
):
    from app.modules.payments.services.reversement_documents import transfer_order_pdf
    from app.modules.payments.services.reversement_service import _is_production

    try:
        pdf = await transfer_order_pdf(db, batch_id, _lang(current_user), production=_is_production())
    except (LookupError, ReversementError) as e:
        raise _http(e)
    return Response(content=pdf, media_type="application/pdf", headers={
        "Content-Disposition": f'attachment; filename="transfer-order-{batch_id}.pdf"',
        "Cache-Control": "no-store",
    })


@router.get("/batches/{batch_id}/statement")
async def batch_statement(
    batch_id: UUID,
    fmt: Literal["pdf", "xlsx"] = Query("pdf", alias="format"),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
):
    from app.modules.payments.services.reversement_documents import statement

    await _readable(db, batch_id, current_user)
    try:
        content = await statement(db, batch_id, _lang(current_user), fmt)
    except (LookupError, ReversementError) as e:
        raise _http(e)
    media = ("application/pdf" if fmt == "pdf"
             else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    return Response(content=content, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="reversement-{batch_id}.{fmt}"',
        "Cache-Control": "no-store",
    })


# ---------------------------------------------------------------- settings

@router.get("/source-accounts")
async def source_accounts(
    entity: str = Query("TESORO", min_length=2, max_length=50, pattern=r"^[A-Za-z_]+$"),
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required_any(*TREASURY_ACTORS)),
):
    from app.modules.payments.services.bank_account_service import mask_number

    rows = await db.fetch("""
        SELECT id, bank_code, label, account_number, is_mock
        FROM entity_bank_accounts
        WHERE entity_code = $1 AND is_active AND accepts_collection
        ORDER BY is_mock, is_primary_collection DESC, bank_code
    """, entity.upper())
    return {"items": [{
        "id": str(r["id"]), "bank_code": r["bank_code"], "label": r["label"],
        "account_number_masked": mask_number(r["account_number"]), "is_mock": r["is_mock"],
    } for r in rows]}


@router.get("/policies")
async def list_policies(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.manage_settings")),
):
    return {"items": await ReversementService.policies(db)}


@router.put("/policies/{entity_code}")
async def set_policy(
    entity_code: str,
    body: PolicyUpdate,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.manage_settings")),
):
    if not (2 <= len(entity_code) <= 50) or not entity_code.replace("_", "").isalpha():
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="INVALID_ENTITY")
    try:
        return await ReversementService.set_policy(db, entity_code, body.policy,
                                                   _uid(current_user), body.notes)
    except ReversementError as e:
        raise _http(e)
