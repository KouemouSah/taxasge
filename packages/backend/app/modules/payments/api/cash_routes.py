"""
Cash sessions API (phase E2) — the agent's drawer.

  GET  /treasury/cash/sessions/current        own drawers + block status
  POST /treasury/cash/sessions/open           explicit opening (optional float)
  POST /treasury/cash/sessions/close          end of day → awaits remittance
  POST /treasury/cash/blocks/{agent_id}/lift  supervisor lifts a remittance block

Sessions are also opened automatically at the first cash payment validated
at the counter or collected in the field (same transaction as the payment).
The remittance, count and booking (E3), arqueo/journal (E4) and stats (E5)
come next.
"""

from decimal import Decimal
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.inspections.services.field_scope import to_http, user_lang
from app.modules.payments.services.cash_session_service import (
    CashSessionService,
    serialize,
)
from app.modules.permissions.middleware.permission_middleware import (
    permission_required,
)
from app.modules.users.models.user import UserResponse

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
