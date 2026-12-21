"""
Collection accounts, routing and payment providers (phases F2 + F6).

GET   /treasury/collection/overview            accounts (masked), routing, coverage
POST  /treasury/collection/accounts            create an account
PATCH /treasury/collection/accounts/{id}       edit (number and bank immutable)
PUT   /treasury/collection/routing             set the mode of an entity channel
GET   /treasury/collection/providers           provider status (no secret values)
GET   /treasury/collection/method-routes       method → provider routes + readiness (F6b)
PUT   /treasury/collection/method-routes       set priority / active flag of a route

Permissions verified in DB (2026-12-19): treasury.manage_settings
(supervisor_tesoro, super_admin) for accounts and routing; webhook.view
(admin, admin_config, supervisor_tesoro, super_admin) for providers.
"""

from __future__ import annotations

from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field

from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.payments.services.bank_account_service import (
    AccountInput,
    BankAccountError,
    BankAccountService,
)
from app.modules.payments.services.connectors.provider_service import providers_status
from app.modules.payments.services.connectors.routing import invalidate_routes_cache, list_routes
from app.modules.permissions.middleware.permission_middleware import permission_required
from app.modules.users.models.user import UserResponse

router = APIRouter(prefix="/treasury/collection", tags=["treasury-collection"])

BankCode = Literal["BANGE", "CCEIBANK", "SGBGE", "ECOBANK", "BGFI"]

_STATUS = {
    "ENTITY_NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "ACCOUNT_ALREADY_EXISTS": status.HTTP_409_CONFLICT,
    "LAST_ACCOUNT_OF_SELF_COLLECTING_ENTITY": status.HTTP_409_CONFLICT,
    "MOCK_FORBIDDEN_IN_PRODUCTION": status.HTTP_409_CONFLICT,
    "ENTITY_HAS_NO_COLLECTION_ACCOUNT": status.HTTP_409_CONFLICT,
    "COLLECTOR_ALWAYS_COLLECTS": status.HTTP_409_CONFLICT,
}


def _http(e: BankAccountError) -> HTTPException:
    return HTTPException(status_code=_STATUS.get(str(e), status.HTTP_400_BAD_REQUEST), detail=str(e))


def _uid(user: UserResponse) -> Optional[UUID]:
    return UUID(str(user.id)) if getattr(user, "id", None) else None


class AccountCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_code: str = Field(..., min_length=2, max_length=50)
    bank_code: BankCode
    label: str = Field(..., min_length=3, max_length=150)
    account_number: str = Field(..., min_length=4, max_length=64, pattern=r"^[A-Za-z0-9 .\-/]+$")
    iban: Optional[str] = Field(None, max_length=64, pattern=r"^[A-Za-z0-9 ]+$")
    accepts_collection: bool = True
    accepts_reversement: bool = False
    is_primary_collection: bool = False
    is_primary_reversement: bool = False
    is_active: bool = True
    notes: Optional[str] = Field(None, max_length=1000)


class AccountUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Optional[str] = Field(None, min_length=3, max_length=150)
    iban: Optional[str] = Field(None, max_length=64, pattern=r"^[A-Za-z0-9 ]*$")
    accepts_collection: Optional[bool] = None
    accepts_reversement: Optional[bool] = None
    is_primary_collection: Optional[bool] = None
    is_primary_reversement: Optional[bool] = None
    is_active: Optional[bool] = None
    notes: Optional[str] = Field(None, max_length=1000)


class RoutingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entity_code: str = Field(..., min_length=2, max_length=50)
    channel: Literal["counter", "bank_transfer", "electronic"]
    mode: Literal["treasury_collects", "entity_collects"]


@router.get("/overview")
async def collection_overview(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.manage_settings")),
):
    return await BankAccountService.overview(db)


@router.post("/accounts", status_code=status.HTTP_201_CREATED)
async def create_account(
    body: AccountCreate,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.manage_settings")),
):
    try:
        return await BankAccountService.create(db, AccountInput(**body.model_dump()), _uid(current_user))
    except BankAccountError as e:
        raise _http(e)


@router.patch("/accounts/{account_id}")
async def update_account(
    account_id: UUID,
    body: AccountUpdate,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.manage_settings")),
):
    changes = body.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="NOTHING_TO_UPDATE")
    try:
        return await BankAccountService.update(db, account_id, changes, _uid(current_user))
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except BankAccountError as e:
        raise _http(e)


@router.put("/routing")
async def set_routing(
    body: RoutingUpdate,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.manage_settings")),
):
    try:
        return await BankAccountService.set_routing(db, body.entity_code, body.channel, body.mode,
                                                    _uid(current_user))
    except BankAccountError as e:
        raise _http(e)


@router.get("/providers")
async def list_providers(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.view")),
):
    return {"providers": await providers_status(db)}


class MethodRouteUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payment_method: Literal["mobile_money", "card", "bank_transfer"]
    provider_code: str = Field(..., pattern=r"^[A-Z][A-Z0-9_]{1,29}$")
    priority: int = Field(..., ge=1, le=999)
    is_active: bool


@router.get("/method-routes")
async def get_method_routes(
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.view")),
):
    """Which providers serve each electronic method, by priority, and
    whether each is ready here (only ready routes reach citizens)."""
    return {"routes": await list_routes(db)}


@router.put("/method-routes")
async def put_method_route(
    body: MethodRouteUpdate,
    current_user: UserResponse = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.manage_settings")),
):
    """Create or update a route. Readiness stays decided by the provider
    profile (enabled + secrets): activating a route to a provider that is
    not ready offers nothing to citizens."""
    if not await db.fetchval("SELECT 1 FROM payment_providers WHERE code = $1", body.provider_code):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="PROVIDER_NOT_FOUND")
    await db.execute("""
        INSERT INTO payment_method_routes (payment_method, provider_code, priority, is_active, updated_by)
        VALUES ($1::payment_method_enum, $2, $3, $4, $5)
        ON CONFLICT (payment_method, provider_code) DO UPDATE
            SET priority = EXCLUDED.priority, is_active = EXCLUDED.is_active,
                updated_by = EXCLUDED.updated_by, updated_at = NOW()
    """, body.payment_method, body.provider_code, body.priority, body.is_active, _uid(current_user))
    invalidate_routes_cache()
    return {"routes": await list_routes(db)}
