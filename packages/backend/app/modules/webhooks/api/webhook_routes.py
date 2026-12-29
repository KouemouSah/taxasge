"""
Webhook Routes - Bank Callback & Reconciliation API

Endpoints:
- POST /webhooks/bange       → BANGE webhook (legacy path, same pipeline)
- POST /webhooks/{bank_code} → Webhook of any configured gateway
- GET  /transactions/...     → Bank transaction management
- GET  /transactions/review  → Gateway events awaiting a treasury decision (F1)
- POST /transactions/review/{event_id}/resolve → apply / refund_required / link
- POST /transactions/reconcile → Manual link bank credit ↔ completed payment
- GET  /bank-configurations  → Bank config management
- GET  /gateways/info        → List registered payment gateways

Security (phase F1): the webhook secret comes from Secret Manager only (503
when missing, never an unsigned notification), constant-time HMAC, events
deduplicated on (bank, reference, status), the amount and currency checked
against the payment, everything applied by GatewayReconciliationService.
"""

from datetime import datetime, timezone
from typing import Dict, Any, Optional, List
from uuid import UUID
import json

import asyncpg
from fastapi import APIRouter, HTTPException, Depends, status, Query, Request
from fastapi.security import HTTPBearer
from loguru import logger
from pydantic import BaseModel, Field

from app.modules.webhooks.models import (
    BankConfigurationCreate,
    BankConfigurationUpdate,
    BankConfigurationResponse,
    BankTransactionResponse,
    BankTransactionListResponse,
    ReconcileRequest,
)
from app.modules.webhooks.repositories import WebhookRepository
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.permissions.middleware.permission_middleware import permission_required
from app.database.connection import get_database
from app.modules.payments.services.gateway_reconciliation_service import (
    BANK_TRANSACTION_CODES,
    MAX_FUTURE_SKEW,
    GatewayEvent,
    GatewayReconciliationService,
    ReviewError,
    normalize_gateway_status,
)

# Import registry for multi-gateway webhook dispatch
from app.modules.payments.services.processors.registry import payment_processor_registry

router = APIRouter(tags=["Webhooks"])
security = HTTPBearer()
repository = WebhookRepository()

MAX_WEBHOOK_BODY = 64 * 1024


def _user_id(current_user) -> Optional[UUID]:
    raw = current_user.id if hasattr(current_user, "id") else current_user.get("sub")
    return UUID(str(raw)) if raw else None


# ========== WEBHOOK CALLBACKS (PUBLIC - SIGNED) ==========

async def _handle_gateway_webhook(bank_code: str, request: Request, db) -> Dict[str, Any]:
    """Verify, parse and hand a bank notification to the reconciliation."""
    gateway_proc = payment_processor_registry.get_gateway_by_bank_code(bank_code)
    if not gateway_proc:
        # Config-driven provider (F6b): its profile carries the signature
        # spec, source IPs and replay window.
        connector = await _config_driven_connector(db, bank_code)
        if connector is not None:
            return await _handle_connector_webhook(connector, request, db)
        logger.warning(f"Webhook received for unconfigured bank: {bank_code}")
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND,
                            detail="No gateway configured for this bank")
    gateway = gateway_proc.gateway

    # Fail closed: without its secret a gateway cannot authenticate anything.
    if not gateway.is_webhook_configured():
        logger.error(f"{bank_code} webhook rejected: secret not configured in Secret Manager")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Webhook not available")

    body_bytes = await request.body()
    if len(body_bytes) > MAX_WEBHOOK_BODY:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail="Payload too large")

    signature = request.headers.get(gateway.get_webhook_signature_header(), "")
    if not signature or not gateway.verify_webhook_signature(body_bytes, signature):
        logger.warning(f"Invalid {bank_code} webhook signature")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Invalid webhook signature")

    try:
        payload_dict = json.loads(body_bytes.decode("utf-8"))
        if not isinstance(payload_dict, dict):
            raise ValueError("payload is not an object")
        data = gateway.parse_webhook_data(payload_dict)
    except Exception as e:
        logger.error(f"Failed to parse {bank_code} webhook payload: {type(e).__name__}")
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Invalid webhook payload")

    provider = str(data.bank_code or "").upper()
    if provider not in BANK_TRANSACTION_CODES \
            and provider != gateway.get_webhook_routing_code().upper():
        # Never re-label an unknown bank as another one. A provider outside
        # the ledger (the simulator) is accepted only on its own route.
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Unknown bank code")
    if not data.bank_reference:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                            detail="Missing bank reference")

    occurred_at = data.transaction_date
    if occurred_at is not None:
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        if occurred_at > datetime.now(timezone.utc) + MAX_FUTURE_SKEW:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Event date in the future")

    return await _reconcile(db, bank_code, GatewayEvent(
            provider=provider,
            provider_reference=str(data.bank_reference),
            status=normalize_gateway_status(data.status),
            source="webhook",
            merchant_reference=data.merchant_reference or None,
            amount=data.amount,
            currency=data.currency,
            occurred_at=occurred_at,
            account_number=data.account_number,
            account_holder_name=data.account_holder_name,
            raw=payload_dict,
        ))


async def _config_driven_connector(db, code: str):
    """ConfigDrivenConnector of an ENABLED config-driven provider, else None."""
    from app.modules.payments.services.connectors.config_driven import ConfigDrivenConnector
    from app.modules.payments.services.connectors.provider_service import _environment, parse_profile
    row = await db.fetchrow("SELECT profile FROM payment_providers WHERE code = $1", code)
    if row is None:
        return None
    try:
        profile = parse_profile(row["profile"])
    except Exception:
        logger.error(f"{code} webhook: invalid provider profile")
        return None
    if profile.integration != "config_driven" or not profile.enabled_in(_environment()):
        return None
    return ConfigDrivenConnector(code, profile, _environment())


async def _handle_connector_webhook(connector, request: Request, db) -> Dict[str, Any]:
    from app.core.client_ip import get_client_ip
    from app.modules.payments.services.connectors.base import (
        NotificationRejected,
        ProviderNotConfigured,
    )
    body_bytes = await request.body()
    if len(body_bytes) > MAX_WEBHOOK_BODY:
        raise HTTPException(status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                            detail="Payload too large")
    try:
        n = connector.verify_notification(body_bytes, dict(request.headers), get_client_ip(request))
    except ProviderNotConfigured:
        logger.error(f"{connector.code} webhook rejected: provider not fully configured")
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Webhook not available")
    except NotificationRejected as e:
        logger.warning(f"{connector.code} webhook rejected: {e}")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail="Invalid webhook notification")
    occurred_at = n.occurred_at
    if occurred_at is not None:
        if occurred_at.tzinfo is None:
            occurred_at = occurred_at.replace(tzinfo=timezone.utc)
        if occurred_at > datetime.now(timezone.utc) + MAX_FUTURE_SKEW:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST,
                                detail="Event date in the future")
    return await _reconcile(db, connector.code, GatewayEvent(
        provider=connector.code,
        provider_reference=n.provider_reference,
        status=n.status,
        source="webhook",
        merchant_reference=str(n.merchant_reference) if n.merchant_reference else None,
        amount=n.amount,
        currency=n.currency,
        occurred_at=occurred_at,
        raw=n.raw,
    ))


async def _reconcile(db, bank_code: str, event: GatewayEvent) -> Dict[str, Any]:
    try:
        out = await GatewayReconciliationService.process_event(db, event)
    except (asyncpg.LockNotAvailableError, asyncpg.QueryCanceledError,
            asyncpg.DeadlockDetectedError):
        # Nothing was recorded (rolled back): the bank retries.
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            detail="Busy, retry later")
    except Exception as e:
        # Nothing was recorded (rolled back): a 5xx makes the bank retry
        # instead of a 200 that would lose the payment.
        logger.error(f"{bank_code} webhook processing failed: {type(e).__name__}: {e}")
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="Processing failed")

    logger.info(
        f"{bank_code} webhook {event.provider_reference}: {out.outcome}"
        + (f" ({out.review_reason})" if out.review_reason else "")
    )
    return {
        "received": True,
        "outcome": "already_processed" if out.duplicate else out.outcome,
        "event_id": str(out.event_id) if out.event_id else None,
    }


@router.post("/bange", status_code=status.HTTP_200_OK)
async def bange_webhook_callback(request: Request, db=Depends(get_database)):
    """BANGE webhook (legacy path). Header X-Bange-Signature: HMAC-SHA256 of
    the raw body (`sha256=<hex>` or `<hex>`). Same pipeline as every bank."""
    return await _handle_gateway_webhook("BANGE", request, db)


# Declared before "/{bank_code}": routes match in declaration order, so the path parameter captured this path.
@router.get("/bank-configurations", response_model=List[BankConfigurationResponse])
async def list_bank_configurations(
    active_only: bool = Query(True, description="Show only active banks"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.view")),
):
    """List bank configurations (requires webhook.view permission)"""
    configs = await repository.list_bank_configs(db, active_only)
    return [BankConfigurationResponse(**c) for c in configs]


# Declared before "/{bank_code}": routes match in declaration order, so the path parameter captured this path.
@router.post("/bank-configurations", response_model=BankConfigurationResponse, status_code=status.HTTP_201_CREATED)
async def create_bank_configuration(
    config: BankConfigurationCreate,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.create"))
):
    """Create bank configuration - Requires webhook.create permission"""

    result = await repository.create_bank_config(db, config)
    admin_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")
    logger.info(f"Super admin {admin_id} created bank config {config.bank_code}")
    return BankConfigurationResponse(**result)


@router.post("/{bank_code}", status_code=status.HTTP_200_OK)
async def generic_webhook_callback(bank_code: str, request: Request, db=Depends(get_database)):
    """Webhook receiver for any configured bank gateway (BANGE, ECOBANK,
    ECOBANK_MPGS, ...). bank_code is only a registry key, never SQL."""
    return await _handle_gateway_webhook(bank_code.upper()[:32], request, db)


# ========== GATEWAYS INFO (ADMIN) ==========

@router.get("/gateways/info")
async def list_registered_gateways(
    current_user: Dict[str, Any] = Depends(get_current_user),
    _: None = Depends(permission_required("webhook.view")),
):
    """
    List all registered payment gateways with their status.
    Requires webhook.view permission.
    """
    gateways = payment_processor_registry.get_registered_gateways()
    gateway_list = []

    for bank_code, proc in gateways.items():
        gateway = proc.gateway if hasattr(proc, "gateway") else None
        if gateway:
            try:
                healthy = await gateway.health_check()
            except Exception:
                healthy = False

            gateway_list.append({
                "bank_code": gateway.bank_code,
                "bank_name": gateway.bank_name,
                "supported_methods": gateway.get_supported_methods(),
                "webhook_signature_header": gateway.get_webhook_signature_header(),
                "webhook_configured": gateway.is_webhook_configured(),
                "healthy": healthy,
            })

    return {"gateways": gateway_list}


# ========== BANK TRANSACTIONS (AUTHENTICATED) ==========

@router.get("/transactions/unreconciled", response_model=BankTransactionListResponse)
async def list_unreconciled_transactions(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None, min_length=1, max_length=200, description="Search by reference, holder name, or account number"),
    status: Optional[str] = Query(None, description="Filter: unreconciled (default), reconciled, failed, all"),
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.view"))
):
    """List bank transactions with optional status filter. Defaults to unreconciled."""

    # Default to unreconciled for backward compatibility; 'all' = no filter
    effective_status = status if status else 'unreconciled'
    if effective_status == 'all':
        effective_status = None

    offset = (page - 1) * page_size
    transactions, total = await repository.list_transactions(
        db, page_size, offset, search=search, status=effective_status
    )

    return BankTransactionListResponse(
        transactions=[BankTransactionResponse(**t) for t in transactions],
        total=total,
        page=page,
        page_size=page_size,
    )


class ReviewResolveRequest(BaseModel):
    """Decision on a gateway event that could not be applied automatically."""
    resolution: str = Field(..., pattern="^(apply|refund_required|link)$",
                            description="apply (late payment, nothing paid since) | "
                                        "refund_required | link (to a completed payment)")
    note: str = Field(..., min_length=10, max_length=1000, description="Justification")
    payment_id: Optional[UUID] = Field(None, description="Completed payment (link only)")


_REVIEW_ERRORS = {
    "INVALID_RESOLUTION": status.HTTP_400_BAD_REQUEST,
    "JUSTIFICATION_REQUIRED": status.HTTP_400_BAD_REQUEST,
    "PAYMENT_REQUIRED": status.HTTP_400_BAD_REQUEST,
}


def _jsonable(row: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for k, v in row.items():
        if isinstance(v, UUID):
            v = str(v)
        elif isinstance(v, datetime):
            v = v.isoformat()
        elif v is not None and k in ("amount", "expected_amount"):
            v = float(v)
        out[k] = v
    return out


@router.get("/transactions/review")
async def list_gateway_reviews(
    open_only: bool = Query(True, description="Only events not resolved yet"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.view_reconciliation")),
):
    """Gateway events the system refused to apply alone (amount / currency
    mismatch, late payment, unknown reference), oldest first."""
    res = await GatewayReconciliationService.list_reviews(
        db, open_only=open_only, limit=page_size, offset=(page - 1) * page_size)
    return {"items": [_jsonable(r) for r in res["items"]], "total": res["total"],
            "page": page, "page_size": page_size}


@router.post("/transactions/review/{event_id}/resolve")
async def resolve_gateway_review(
    event_id: UUID,
    body: ReviewResolveRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("treasury.reconcile")),
):
    """apply: the late payment completes (only if nothing was paid since);
    refund_required: the credit is disputed, an open payment is cancelled;
    link: the credit belongs to another completed payment."""
    user_id = _user_id(current_user)
    try:
        result = await GatewayReconciliationService.resolve_review(
            db, event_id, body.resolution, body.note, user_id, payment_id=body.payment_id)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ReviewError as e:
        raise HTTPException(status_code=_REVIEW_ERRORS.get(str(e), status.HTTP_409_CONFLICT),
                            detail=str(e))
    except asyncpg.LockNotAvailableError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="PAYMENT_BUSY")
    logger.info(f"Gateway review {event_id} resolved by {user_id}: {body.resolution}")
    return result


@router.get("/transactions/search-payments")
async def search_payments_for_reconciliation(
    q: str = Query(..., min_length=2, max_length=100, description="Search by reference, payer name, or amount"),
    currency: Optional[str] = Query(None, description="Filter by currency code"),
    limit: int = Query(10, ge=1, le=50),
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.view")),
):
    """Search completed service_payments for manual reconciliation ComboBox"""
    search_pattern = f"%{q}%"

    query = """
        SELECT sp.id, sp.payment_reference, sp.total_amount, sp.currency,
               sp.payment_method::text,
               COALESCE(sp.validated_at, sp.created_at) as payment_date,
               u.full_name as payer_name, u.email as payer_email
        FROM service_payments sp
        JOIN users u ON u.id = sp.user_id
        WHERE sp.workflow_status = 'completed'
          AND sp.bank_transaction_id IS NULL
          AND (
              sp.payment_reference ILIKE $1
              OR u.full_name ILIKE $1
              OR CAST(sp.total_amount AS TEXT) LIKE $1
          )
    """
    params: list = [search_pattern]
    param_idx = 2

    if currency:
        query += f" AND sp.currency = ${param_idx}"
        params.append(currency)
        param_idx += 1

    query += f" ORDER BY sp.validated_at DESC NULLS LAST LIMIT ${param_idx}"
    params.append(limit)

    results = await db.fetch(query, *params)
    return {
        "payments": [
            {
                "id": str(r["id"]),
                "paymentReference": r["payment_reference"],
                "totalAmount": float(r["total_amount"]) if r["total_amount"] else 0,
                "currency": r["currency"],
                "paymentMethod": r["payment_method"],
                "paymentDate": str(r["payment_date"]) if r["payment_date"] else None,
                "payerName": r["payer_name"],
                "payerEmail": r["payer_email"],
            }
            for r in results
        ]
    }


@router.get("/transactions/{transaction_id}", response_model=BankTransactionResponse)
async def get_bank_transaction(
    transaction_id: str,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.view"))
):
    """Get bank transaction by ID - Requires webhook.view permission"""

    transaction = await repository.get_transaction_by_id(db, transaction_id)
    if not transaction:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Transaction not found")

    return BankTransactionResponse(**transaction)


@router.post("/transactions/reconcile", response_model=BankTransactionResponse)
async def manual_reconcile(
    reconcile: ReconcileRequest,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.update"))
):
    """
    Manual link of a bank credit to a COMPLETED payment (webhook.update).

    Guarded (phase F1): same amount and currency, the credit still
    unreconciled, the payment completed and not linked to another credit.
    Links both ways and closes a review opened on this credit.
    """
    user_id = _user_id(current_user)
    try:
        payment_id = UUID(reconcile.service_payment_id)
        bt_id = UUID(reconcile.bank_transaction_id)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid id")

    try:
        async with db.transaction():
            await db.execute("SET LOCAL lock_timeout = '3s'")
            p = await db.fetchrow(
                "SELECT * FROM service_payments WHERE id = $1 FOR UPDATE", payment_id)
            if not p:
                raise LookupError("PAYMENT_NOT_FOUND")
            await GatewayReconciliationService.link_bank_transaction(db, bt_id, dict(p), user_id)
    except LookupError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except ReviewError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except asyncpg.LockNotAvailableError:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="PAYMENT_BUSY")

    logger.info(f"Admin {user_id} linked bank transaction {bt_id} to payment {payment_id}")
    transaction = await repository.get_transaction_by_id(db, str(bt_id))
    return BankTransactionResponse(**transaction)


# ========== BANK CONFIGURATIONS (ADMIN) ==========


@router.put("/bank-configurations/{config_id}", response_model=BankConfigurationResponse)
async def update_bank_configuration(
    config_id: int,
    update_data: BankConfigurationUpdate,
    current_user: Dict[str, Any] = Depends(get_current_user),
    db=Depends(get_database),
    _: None = Depends(permission_required("webhook.update"))
):
    """Update bank configuration - Requires webhook.update permission"""

    updated = await repository.update_bank_config(db, config_id, update_data)
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bank configuration not found")

    admin_id = current_user.id if hasattr(current_user, 'id') else current_user.get("sub")
    logger.info(f"Super admin {admin_id} updated bank config {config_id}")
    return BankConfigurationResponse(**updated)
