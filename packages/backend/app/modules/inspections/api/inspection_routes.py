"""Inspection Routes — API endpoints for field inspections.

Prefix: /api/v1/inspections

11 endpoints for field agents + supervisor dashboard + cron.
"""

import logging
from typing import Optional
from uuid import UUID
from datetime import date

from fastapi import APIRouter, HTTPException, Depends, Query, Request, UploadFile, File, Form
from fastapi.responses import JSONResponse

from app.core.idempotency import (
    IDEMPOTENCY_HEADER,
    _validate_idempotency_key,
    check_idempotency_or_replay,
    store_idempotency_result,
)
from app.database.connection import get_database
from app.modules.auth.middleware.auth_middleware import get_current_user
from app.modules.users.models.user import UserResponse
from app.modules.permissions.middleware.permission_middleware import (
    permission_required,
)
from app.modules.inspections.models.inspection import (
    InspectionCreate,
    InspectionUpdate,
    InspectionCompleteRequest,
    MiseEnDemeureRequest,
    SealProposeRequest,
    SealApproveRequest,
    InspectionCancelRequest,
    SealLiftRequest,
    FieldCollectRequest,
    InspectionResponse,
    InspectionListResponse,
    InspectionListItem,
    InspectionStats,
    SupervisorDashboardResponse,
    ReconciliationResponse,
    ReconciliationItem,
    OffSiteReviewRequest,
    CompanyLocationResetRequest,
)
from app.modules.inspections.services.inspection_service import (
    InspectionService,
)
from app.modules.inspections.services.field_evidence_service import (
    FieldEvidenceService,
    signed_url as signed_url_for,
)
from app.modules.inspections.services.field_scope import (
    FieldError,
    ensure_in_scope,
    location_filter,
    to_http,
    user_lang,
    pdf_language,
)
from app.modules.inspections.repositories.inspection_repository import (
    InspectionRepository,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/inspections", tags=["Field Inspections"])


# Centralized cron authentication (fail-closed)
from app.core.cron_auth import verify_cron_auth  # noqa: F401 — used as Depends()


async def _respond(db, row) -> InspectionResponse:
    """Inspection response with live evidence: photos as short-lived signed
    URLs generated now (the DB keeps storage paths only) + evidence ledger."""
    data = dict(row)
    evidence = await FieldEvidenceService.list_evidence(db, data["id"])
    data["evidence"] = evidence
    data["photos"] = [e["url"] for e in evidence if e["kind"] == "photo" and e["url"]]
    return InspectionResponse(**data)


# ============================================================
# Static paths BEFORE /{id}
# ============================================================


@router.post("/", response_model=InspectionResponse, status_code=201)
async def create_inspection(
    data: InspectionCreate,
    request: Request,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.create")),
):
    """Create a new field inspection for a commercial license.

    Plan P3: Idempotency-Key header supported (secondary defense — primary
    protection is the UNIQUE(agent_id, company_id, inspection_date) constraint).
    """
    user_uuid = UUID(current_user.id)

    # Idempotency replay guard
    cached = await check_idempotency_or_replay(
        request, user_uuid, endpoint_key="create_inspection",
    )
    if cached is not None:
        return JSONResponse(
            content=cached,
            headers={"Idempotency-Replay": "true"},
            status_code=201,
        )

    try:
        async with db.transaction():
            result = await InspectionService.create_inspection(
                db, user_uuid,
                data.license_id, data.company_id,
                notes=data.notes,
                mission_id=data.mission_id,
                zone_id=data.zone_id,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    except Exception as e:
        err_str = str(e).lower()
        if "unique" in err_str or "duplicate" in err_str:
            raise HTTPException(
                status_code=409,
                detail="An inspection already exists for this company today. "
                       "You can only create one inspection per company per day."
            )
        raise

    # Store result for future replay (24h)
    # Serialize Pydantic response once for JSON caching
    response = await _respond(db, result)
    await store_idempotency_result(
        request, user_uuid, endpoint_key="create_inspection",
        result=response.model_dump(mode="json"),
    )
    return response


@router.get("/", response_model=InspectionListResponse)
async def list_inspections(
    inspection_date: Optional[date] = Query(None),
    status: Optional[str] = Query(None),
    agent_id: Optional[UUID] = Query(None),
    zone_code: Optional[str] = Query(None),
    result: Optional[str] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    search: Optional[str] = Query(None, max_length=100),
    has_payment: Optional[bool] = Query(None),
    has_med: Optional[bool] = Query(None),
    has_seal: Optional[bool] = Query(None),
    sort_by: Optional[str] = Query(None, pattern="^(inspection_date|created_at|payment_amount|company_name|status|result)$"),
    sort_dir: Optional[str] = Query("desc", pattern="^(asc|desc)$"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_own")),
):
    """List inspections with advanced filters. Supervisors see entity-wide."""
    try:
        ctx = await InspectionService.resolve_inspector_context(
            db, UUID(current_user.id)
        )
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))

    filters = {
        "inspection_date": inspection_date, "status": status,
        "agent_id": agent_id, "zone_code": zone_code, "result": result,
        "date_from": date_from, "date_to": date_to, "search": search,
        "has_payment": has_payment, "has_med": has_med, "has_seal": has_seal,
        "sort_by": sort_by, "sort_dir": sort_dir or "desc",
    }

    if ctx["is_supervisor"]:
        items, total = await InspectionRepository.list_by_entity(
            db, ctx["entity_id"],
            page=page, page_size=page_size,
            entity_location_id=location_filter(ctx),
            **{k: v for k, v in filters.items() if v is not None},
        )
    else:
        items, total = await InspectionRepository.list_by_agent(
            db, UUID(current_user.id),
            inspection_date=inspection_date,
            date_from=date_from,
            date_to=date_to,
            status=status,
            result=result,
            search=search,
            page=page, page_size=page_size,
        )

    return InspectionListResponse(
        items=[InspectionListItem(**item) for item in items],
        total=total, page=page, page_size=page_size,
    )


@router.get("/stats", response_model=InspectionStats)
async def get_inspection_stats(
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_own")),
):
    """Get inspection stats for current agent or entity."""
    try:
        ctx = await InspectionService.resolve_inspector_context(
            db, UUID(current_user.id)
        )
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))

    if ctx["is_supervisor"]:
        stats = await InspectionRepository.get_stats(
            db, entity_id=ctx["entity_id"],
            date_from=date_from, date_to=date_to,
            entity_location_id=location_filter(ctx),
        )
    else:
        stats = await InspectionRepository.get_stats(
            db, agent_id=UUID(current_user.id),
            date_from=date_from, date_to=date_to,
        )

    return InspectionStats(**stats)


@router.get("/reconcile", response_model=ReconciliationResponse)
async def get_reconciliation(
    target_date: Optional[date] = Query(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.collect_payment")),
):
    """Get agent's cash collections for reconciliation."""
    items, total_amount = await InspectionRepository.get_unreconciled_cash(
        db, UUID(current_user.id), target_date=target_date,
    )
    return ReconciliationResponse(
        items=[ReconciliationItem(**item) for item in items],
        total_amount=total_amount,
        total_count=len(items),
    )


@router.get("/reconcile/supervisor")
async def get_supervisor_reconciliation(
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.reconcile_validate")),
):
    """Supervisor: list field collections pending reconciliation.

    Returns all service_payments with workflow_status='field_collected'
    scoped to the supervisor's entity.
    """
    try:
        ctx = await InspectionService.resolve_inspector_context(
            db, UUID(current_user.id)
        )
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))

    if not ctx["is_supervisor"]:
        raise HTTPException(status_code=403, detail="Supervisor only")

    # CTE: pending field collections + agent info + company info
    rows = await db.fetch("""
        WITH pending_field AS (
            SELECT sp.id, sp.payment_reference, sp.total_amount,
                   sp.collected_by, sp.field_inspection_id,
                   sp.entity_code, sp.fee_type,
                   sp.created_at,
                   u.full_name AS agent_name,
                   fi.company_id, fi.inspection_date
            FROM service_payments sp
            JOIN users u ON u.id = sp.collected_by
            JOIN field_inspections fi ON fi.id = sp.field_inspection_id
            WHERE sp.collection_type = 'field'
              AND sp.workflow_status = 'field_collected'
              AND fi.entity_id = $1
              AND ($2::uuid IS NULL OR fi.entity_location_id = $2)
        )
        SELECT pf.*,
               c.legal_name AS company_name,
               COALESCE(c.nif, c.registration_number) AS company_nif
        FROM pending_field pf
        LEFT JOIN companies c ON c.id = pf.company_id
        ORDER BY pf.created_at ASC
    """, ctx["entity_id"], location_filter(ctx))

    items = [dict(r) for r in rows]
    total = sum(r.get("total_amount") or 0 for r in items)

    return {
        "items": items,
        "total_amount": float(total),
        "total_count": len(items),
        "entity_code": ctx["entity_code"],
    }


@router.post(
    "/reconcile/supervisor/{payment_id}/validate",
    status_code=410,
    deprecated=True,
)
async def validate_field_reconciliation(
    payment_id: UUID,
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.reconcile_validate")),
):
    """Superseded by the cash module (phase E3, decisions 2026-12-19).

    Field cash is no longer certified one payment at a time without a
    count: the inspector hands the whole field drawer over
    (POST /treasury/cash/sessions/{id}/remit, QR) and the site supervisor
    counts it (POST /treasury/cash/sessions/{id}/count). Booking the drawer
    completes its field payments (obligations routed, REC receipts).
    Answers 410 Gone with the coded, translated reason.
    """
    from app.modules.inspections.services.field_scope import error_detail
    raise HTTPException(
        status_code=410,
        detail=error_detail("CASH_FIELD_RECONCILE_MOVED", lang=user_lang(current_user)),
    )


@router.get("/verify")
async def verify_license(
    license_id: Optional[UUID] = Query(None),
    nif: Optional[str] = Query(None, max_length=20, description="NIF (GExxxxx) or registration number (PE-xxxxxx)"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.create")),
):
    """Verify a license for field inspection (by license_id, NIF, or registration number).

    OWASP A04: Rate-limited to 30 requests/minute per agent to prevent NIF enumeration.
    """
    # Rate limit: 30 req/min per user
    try:
        from app.core.cache import check_rate_limit
        allowed, remaining = await check_rate_limit(
            current_user.id, "/inspections/verify", 30, 60
        )
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Try again in 1 minute.",
                headers={"Retry-After": "60"},
            )
    except ImportError:
        pass  # Cache not available — skip rate limit (dev mode)

    try:
        result = await InspectionService.verify_license_for_agent(
            db, UUID(current_user.id),
            license_id=license_id, nif=nif,
        )
    except ValueError as e:
        err = str(e)
        if "not found" in err.lower():
            raise HTTPException(status_code=404, detail=err)
        raise HTTPException(status_code=422, detail=err)
    return result


@router.get("/supervisor/dashboard", response_model=SupervisorDashboardResponse)
async def get_supervisor_dashboard(
    entity_location_id: Optional[UUID] = Query(None, description="Filter stats by site location"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_entity")),
):
    """Supervisor inspection dashboard with KPIs, alerts, pending seals.

    Main-office supervisors can pass entity_location_id to scope stats
    to a specific site. Without it, shows all locations aggregated.
    Non-main-office supervisors are always scoped to their own site.
    """
    try:
        result = await InspectionService.get_supervisor_dashboard(
            db, UUID(current_user.id),
            entity_location_id=entity_location_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    return SupervisorDashboardResponse(**result)


@router.get("/supervisor/live-status")
async def get_live_agent_status(
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_entity")),
):
    """Real-time agent status for supervisor: active/idle/offline + live counters.

    Cached in Redis for 30s. Rate limited to 30 req/min.
    """
    from app.core.cache import check_rate_limit
    allowed, remaining = await check_rate_limit(
        current_user.id, "live_status", 30, 60
    )
    if not allowed:
        raise HTTPException(status_code=429, detail="Rate limit exceeded")

    try:
        ctx = await InspectionService.resolve_inspector_context(
            db, UUID(current_user.id)
        )
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))

    if not ctx["is_supervisor"]:
        raise HTTPException(status_code=403, detail="Supervisor only")

    # Location scoping — same rule as every field route (field_scope)
    location_id = location_filter(ctx)

    result = await InspectionService.get_live_agent_status(
        db, ctx["entity_id"], entity_location_id=location_id
    )
    return result


@router.post("/cron/escalate-seals")
async def cron_escalate_seals(
    db=Depends(get_database),
    _=Depends(verify_cron_auth),
):
    """Cron: escalate seal proposals left unanswered past
    FIELD_SEAL_ESCALATION_HOURS. Never approves (decision 2026-12-18)."""
    async with db.transaction():
        count = await InspectionService.escalate_pending_seals(db)
    return {"escalated": count}


# ============================================================
# Dynamic paths — /{id}
# NOTE: Mission routes registered as SEPARATE router in main.py
# with prefix /api/v1/inspections/missions to avoid catch-all conflict.
# ============================================================


async def _authorize_inspection_read(db, inspection_id: UUID, current_user) -> dict:
    """Load an inspection the caller may read — IDOR guard shared by the detail
    and the three PDF downloads (agent: own inspections; supervisor: own entity).

    The downloads (report, mise en demeure, seal) previously had no check: any
    holder of the permission could fetch any business's PDF by inspection id.
    """
    inspection = await InspectionRepository.get_by_id(db, inspection_id)
    if not inspection:
        raise HTTPException(status_code=404, detail="Inspection not found")

    try:
        ctx = await InspectionService.resolve_inspector_context(
            db, UUID(current_user.id)
        )
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))

    # IDOR: agent sees own, supervisor sees entity
    if not ctx["is_supervisor"] and str(inspection["agent_id"]) != str(current_user.id):
        raise HTTPException(status_code=403, detail="Cannot view another agent's inspection")
    if ctx["is_supervisor"] and str(inspection["agent_id"]) != str(current_user.id):
        try:
            ensure_in_scope(ctx, inspection["entity_id"], inspection["entity_location_id"])
        except FieldError as e:
            raise to_http(e, user_lang(current_user))
    return inspection


@router.get("/{inspection_id}", response_model=InspectionResponse)
async def get_inspection(
    inspection_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_own")),
):
    """Get inspection detail — IDOR-protected (agent sees own, supervisor sees entity)."""
    inspection = await _authorize_inspection_read(db, inspection_id, current_user)
    return await _respond(db, inspection)


@router.put("/{inspection_id}", response_model=InspectionResponse)
async def update_inspection(
    inspection_id: UUID,
    data: InspectionUpdate,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.create")),
):
    """Update inspection during field work (photos, GPS, notes, activity)."""
    try:
        async with db.transaction():
            result = await InspectionService.update_inspection(
                db, inspection_id, UUID(current_user.id),
                data.model_dump(exclude_unset=True),
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return await _respond(db, result)


@router.post("/{inspection_id}/complete", response_model=InspectionResponse)
async def complete_inspection(
    inspection_id: UUID,
    data: InspectionCompleteRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.create")),
):
    """Complete an inspection (mark as conforme/non_conforme)."""
    try:
        async with db.transaction():
            result = await InspectionService.complete_inspection(
                db, inspection_id, UUID(current_user.id),
                notes=data.notes,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return await _respond(db, result)


@router.post("/{inspection_id}/mise-en-demeure", response_model=InspectionResponse)
async def issue_mise_en_demeure(
    inspection_id: UUID,
    data: MiseEnDemeureRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.mise_en_demeure")),
):
    """Issue a formal notice (mise en demeure) with 72h deadline."""
    try:
        async with db.transaction():
            result = await InspectionService.issue_mise_en_demeure(
                db, inspection_id, UUID(current_user.id),
                obligation_ids=data.obligation_ids,
                deadline_hours=data.deadline_hours,
                notes=data.notes,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return await _respond(db, result)


@router.post("/{inspection_id}/seal", response_model=InspectionResponse)
async def propose_seal(
    inspection_id: UUID,
    data: SealProposeRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.seal_propose")),
):
    """Propose sealing a business (requires supervisor approval)."""
    try:
        async with db.transaction():
            result = await InspectionService.propose_seal(
                db, inspection_id, UUID(current_user.id),
                reason=data.reason.value,
                notes=data.notes,
                photo=data.photo,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return await _respond(db, result)


@router.post("/{inspection_id}/seal/approve", response_model=InspectionResponse)
async def approve_seal(
    inspection_id: UUID,
    data: SealApproveRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.seal_approve")),
):
    """Supervisor approves or rejects a seal proposal."""
    try:
        async with db.transaction():
            result = await InspectionService.approve_seal(
                db, inspection_id, UUID(current_user.id),
                approved=data.approved,
                notes=data.notes,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return await _respond(db, result)


@router.post("/{inspection_id}/cancel", response_model=InspectionResponse)
async def cancel_inspection(
    inspection_id: UUID,
    data: InspectionCancelRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.create")),
):
    """Cancel an inspection: its agent while nothing is at stake, a
    supervisor in scope (with a reason) also after a formal notice (M2)."""
    try:
        async with db.transaction():
            result = await InspectionService.cancel_inspection(
                db, inspection_id, UUID(current_user.id), reason=data.reason,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return await _respond(db, result)


@router.post("/{inspection_id}/seal/lift", response_model=InspectionResponse)
async def lift_seal(
    inspection_id: UUID,
    data: SealLiftRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.seal_approve")),
):
    """Supervisor lifts an approved seal: the licence is reactivated.
    Justification required unless the formal notice debt is settled (M2)."""
    try:
        async with db.transaction():
            result = await InspectionService.lift_seal(
                db, inspection_id, UUID(current_user.id), reason=data.reason,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return await _respond(db, result)


@router.post("/{inspection_id}/collect")
async def collect_payment(
    inspection_id: UUID,
    data: FieldCollectRequest,
    request: Request,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.collect_payment")),
):
    """Collect a field payment (cash only — decision 2026-12-18).

    Phase M1:
      - Idempotency-Key is stored in the DB with the payment (unique per
        collector): a network retry returns the payment already created
        (header Idempotency-Replay: true), even across instances — the old
        cache guard was a non-atomic GET/SET that failed open.
      - At most one live field payment per inspection (unique index) and
        the inspection row is locked during the collection.
      - Mobile money is refused (FIELD_METHOD_NOT_ALLOWED): the citizen pays
        online, where the gateway confirms the transaction.
      - Rate-limited 20/min/user; fee_type/ministry scope enforced.
    """
    from app.modules.inspections.services.collection_service import (
        CollectionService,
    )

    user_uuid = UUID(current_user.id)
    lang = user_lang(current_user)

    # Rate limit (Plan P3 Q4 revised): 20 collect calls / min / user
    try:
        from app.core.cache import check_rate_limit
        allowed, _remaining = await check_rate_limit(
            current_user.id, "/inspections/collect", 20, 60
        )
        if not allowed:
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded for field collection. Retry in 1 minute.",
                headers={"Retry-After": "60"},
            )
    except ImportError:
        pass  # Cache not available in dev mode

    client_key = _validate_idempotency_key(request.headers.get(IDEMPOTENCY_HEADER))

    try:
        async with db.transaction():
            result = await CollectionService.collect_field_payment(
                db, inspection_id, user_uuid,
                obligation_ids=data.obligation_ids,
                method=data.method,
                amount=data.amount,
                phone_number=data.phone_number,
                notes=data.notes,
                client_key=client_key,
            )
    except FieldError as e:
        raise to_http(e, lang)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    if result.get("replayed"):
        return JSONResponse(content=result, headers={"Idempotency-Replay": "true"})
    return result


# ============================================================
# Photo Upload (Firebase Storage — batch on validation)
# Pattern: Photos uploaded to Firebase only when inspection is finalized.
# During field work, photos are sent as multipart form data to this endpoint
# which uploads them immediately to Firebase and records them.
# This ensures photos are persisted even if the agent loses connection later.
# ============================================================


@router.post("/{inspection_id}/photos")
async def upload_inspection_photo(
    inspection_id: UUID,
    file: UploadFile = File(...),
    captured_at: Optional[str] = Form(None),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.create")),
):
    """Upload one photo (M3 evidence).

    The server sniffs the bytes (real JPEG/PNG/WebP, the declared type is
    ignored), extracts then strips EXIF, stores the copy under a unique
    server-side path, records SHA-256 + server time in the append-only
    evidence ledger. Uploaded immediately during field work so nothing is
    lost if the connection drops later.
    """
    content = await file.read(5 * 1024 * 1024 + 1)
    try:
        async with db.transaction():
            row = await FieldEvidenceService.add_photo(
                db, inspection_id, UUID(current_user.id), content,
                device_captured_at=captured_at,
            )
            count = await FieldEvidenceService.photo_count(db, inspection_id)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    url = await signed_url_for(row["file_path"])
    return {
        "evidence_id": str(row["id"]),
        "url": url,
        "sha256": row["sha256"],
        "file_size": row["size_bytes"],
        "server_received_at": row["server_received_at"].isoformat(),
        "exif_distance_m": float(row["exif_distance_m"]) if row["exif_distance_m"] is not None else None,
        "photo_count": count,
    }


@router.delete("/{inspection_id}/photos/{evidence_id}")
async def delete_inspection_photo(
    inspection_id: UUID,
    evidence_id: UUID,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.create")),
):
    """Withdraw a photo while the inspection is in progress. The evidence
    ledger keeps the row and its hash (soft delete, append-only)."""
    try:
        async with db.transaction():
            remaining = await FieldEvidenceService.remove_photo(
                db, inspection_id, UUID(current_user.id), evidence_id,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return {"removed": str(evidence_id), "remaining": remaining}


# ============================================================
# M3 — Off-site review & company position (supervisor)
# ============================================================


async def _supervisor_ctx(db, current_user) -> dict:
    try:
        ctx = await InspectionService.resolve_inspector_context(db, UUID(current_user.id))
    except ValueError as e:
        raise HTTPException(status_code=403, detail=str(e))
    if not ctx["is_supervisor"]:
        raise to_http(FieldError("SUPERVISOR_ONLY"), user_lang(current_user))
    return ctx


@router.get("/supervisor/off-site")
async def list_off_site_inspections(
    reviewed: bool = Query(False),
    limit: int = Query(50, ge=1, le=200),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_entity")),
):
    """Inspections farther than FIELD_OFFSITE_DISTANCE_M from the recorded
    company position, in the caller's scope (to review / reviewed)."""
    ctx = await _supervisor_ctx(db, current_user)
    try:
        items = await FieldEvidenceService.off_site_list(db, ctx, reviewed=reviewed, limit=limit)
    except ValueError as e:
        raise to_http(e, user_lang(current_user))
    return {"items": items, "total": len(items)}


@router.post("/{inspection_id}/off-site/review")
async def review_off_site_inspection(
    inspection_id: UUID,
    data: OffSiteReviewRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.seal_approve")),
):
    """Supervisor acknowledges an off-site flag with a justification."""
    ctx = await _supervisor_ctx(db, current_user)
    try:
        async with db.transaction():
            return await FieldEvidenceService.review_off_site(
                db, ctx, inspection_id, UUID(current_user.id), data.note,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


@router.post("/companies/{company_id}/location/reset")
async def reset_company_location(
    company_id: UUID,
    data: CompanyLocationResetRequest,
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.seal_approve")),
):
    """Clear a wrong company position (audited); the next precise visit
    captures it again."""
    ctx = await _supervisor_ctx(db, current_user)
    try:
        async with db.transaction():
            return await FieldEvidenceService.reset_company_location(
                db, ctx, company_id, UUID(current_user.id), data.reason,
            )
    except ValueError as e:
        raise to_http(e, user_lang(current_user))


# ============================================================
# PDF Downloads
# ============================================================


@router.get("/{inspection_id}/download-report")
async def download_inspection_report(
    inspection_id: UUID,
    language: Optional[str] = Query(None, pattern="^(es|fr|en)$"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.view_own")),
):
    """Download inspection report as PDF."""
    await _authorize_inspection_read(db, inspection_id, current_user)  # BOLA 4b-2
    from fastapi.responses import Response
    from app.modules.inspections.services.inspection_pdf_service import (
        inspection_pdf_service,
    )

    try:
        pdf_bytes = await inspection_pdf_service.generate_inspection_report(
            db, str(inspection_id), language or pdf_language(current_user),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        logger.error(f"PDF generation failed: {e}")
        raise HTTPException(status_code=500, detail="PDF generation failed")

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="inspection-{inspection_id}.pdf"',
        },
    )


@router.get("/{inspection_id}/download-med")
async def download_med_pdf(
    inspection_id: UUID,
    language: Optional[str] = Query(None, pattern="^(es|fr|en)$"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.mise_en_demeure")),
):
    """Download mise en demeure as PDF."""
    await _authorize_inspection_read(db, inspection_id, current_user)  # BOLA 4b-2
    from fastapi.responses import Response
    from app.modules.inspections.services.inspection_pdf_service import (
        inspection_pdf_service,
    )

    try:
        pdf_bytes = await inspection_pdf_service.generate_med_pdf(
            db, str(inspection_id), language or pdf_language(current_user),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        logger.error(f"PDF generation failed: {e}")
        raise HTTPException(status_code=500, detail="PDF generation failed")

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="med-{inspection_id}.pdf"',
        },
    )


@router.get("/{inspection_id}/download-seal")
async def download_seal_pdf(
    inspection_id: UUID,
    language: Optional[str] = Query(None, pattern="^(es|fr|en)$"),
    db=Depends(get_database),
    current_user: UserResponse = Depends(get_current_user),
    _: None = Depends(permission_required("inspection.seal_approve")),
):
    """Download seal report (PV de scellé) as PDF."""
    await _authorize_inspection_read(db, inspection_id, current_user)  # BOLA 4b-2
    from fastapi.responses import Response
    from app.modules.inspections.services.inspection_pdf_service import (
        inspection_pdf_service,
    )

    try:
        pdf_bytes = await inspection_pdf_service.generate_seal_pdf(
            db, str(inspection_id), language or pdf_language(current_user),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RuntimeError as e:
        logger.error(f"PDF generation failed: {e}")
        raise HTTPException(status_code=500, detail="PDF generation failed")

    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="seal-pv-{inspection_id}.pdf"',
        },
    )


