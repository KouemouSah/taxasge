"""Inspection Service — Business logic for field inspections.

Fixes: D1 (dynamic roles from BD), H6/H7 (configurable deadlines),
       OWASP A08 (signature integrity hash), A09 (audit trail)
"""

import hashlib
import json
import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, List, Optional
from uuid import UUID

from app.modules.inspections.repositories.inspection_repository import (
    InspectionRepository,
)
from app.modules.inspections.services.field_scope import (
    FieldConflictError,
    FieldError,
    FieldScopeError,
    ensure_in_scope,
    ensure_jurisdiction,
    location_filter,
)

logger = logging.getLogger(__name__)

MAX_SEAL_NOTES_LENGTH = 2000

# Obligation states that count as paid (same as the phase C registry).
PAID_OBLIGATION_STATES = ("paid", "processing", "completed", "waived")


async def agent_obligation_scope(conn, user_id: UUID):
    """(allowed_fee_types, required_ministry_id) of an OMS agent, or None
    for a non-OMS user. National entities inspect anywhere but only act on
    the obligations of their own entity (decision 2026-12-18)."""
    from app.modules.fiscal_services.services.oms_agent_service import (
        OmsAgentService,
    )
    try:
        oms_ctx = await OmsAgentService.resolve_agent_context(conn, user_id)
    except ValueError:
        return None
    return OmsAgentService.compute_collection_scope(oms_ctx)


def obligations_out_of_scope(obligations, scope) -> List:
    """Obligations the agent may not act on (empty = all in scope)."""
    from app.modules.fiscal_services.services.oms_agent_service import (
        OmsAgentService,
    )
    if scope is None:
        return list(obligations)
    allowed, ministry = scope
    return OmsAgentService.check_obligations_in_scope(obligations, allowed, ministry)


async def _log_audit(conn, user_id: UUID, action: str, entity_type: str,
                     entity_id: str, details: Optional[Dict] = None):
    """OWASP A09: Persistent audit trail for critical inspection actions."""
    try:
        # Savepoint: a failed audit insert must not abort the caller's
        # transaction (the warning below would otherwise hide a rollback).
        async with conn.transaction():
            await conn.execute("""
                INSERT INTO audit_logs (user_id, action, entity_type, entity_id,
                                        new_values, ip_address, created_at)
                VALUES ($1, $2, $3, $4, $5, '0.0.0.0'::inet, NOW())
            """, user_id, action, entity_type, entity_id,
                __import__("json").dumps(details or {}))
    except Exception as e:
        logger.warning(f"Audit log failed for {action}/{entity_id}: {e}")


def completion_result(activity_conforme, unpaid_count: int) -> str:
    """conforme only when the activity matches AND nothing is unpaid."""
    if activity_conforme is False or (unpaid_count or 0) > 0:
        return "non_conforme"
    return "conforme"


def signature_hash(signature: str, user_id, signed_at: datetime) -> str:
    """SHA-256 (hex, 64) of signature data, signer and server timestamp."""
    return hashlib.sha256(
        f"{signature}|{user_id}|{signed_at.isoformat()}".encode()
    ).hexdigest()


class InspectionService:
    """Business logic for field inspections."""

    @staticmethod
    async def resolve_inspector_context(conn, user_id: UUID) -> Dict:
        """Resolve agent's context for inspections.

        Fix D1: Roles are checked dynamically via permission 'inspection.create'
        in the BD instead of a hardcoded set. Any role with this permission
        can perform inspections without code changes.
        """
        row = await conn.fetchrow("""
            SELECT
                ap.id AS agent_profile_id,
                ap.entity_id, ap.entity_location_id,
                ap.is_supervisor,
                e.code AS entity_code,
                el.region, el.city_id,
                COALESCE(el.is_main_office, false) AS is_main_office,
                r.code AS role_code,
                EXISTS(
                    SELECT 1 FROM role_permissions rp2
                    JOIN permissions p2 ON p2.id = rp2.permission_id
                    WHERE rp2.role_id = r.id AND p2.name = 'inspection.create'
                ) AS has_inspection_permission,
                EXISTS(
                    SELECT 1 FROM role_permissions rp3
                    JOIN permissions p3 ON p3.id = rp3.permission_id
                    WHERE rp3.role_id = r.id AND p3.name = 'inspection.seal_approve'
                ) AS has_seal_approve
            FROM agent_profiles ap
            JOIN entities e ON e.id = ap.entity_id
            JOIN entity_locations el ON el.id = ap.entity_location_id
            JOIN users u ON u.id = ap.user_id
            JOIN roles r ON r.id = u.role_id
            WHERE ap.user_id = $1
              AND ap.is_active = true
        """, user_id)

        if not row:
            raise ValueError("No active agent profile found")

        role_code = row["role_code"]
        has_permission = row["has_inspection_permission"]
        is_supervisor = row["is_supervisor"] or row["has_seal_approve"]

        if not has_permission and not is_supervisor:
            raise ValueError(
                f"Role '{role_code}' does not have inspection permissions"
            )

        # City scope: only supervisors at main office get global visibility
        is_main_office = row["is_main_office"]
        has_global_scope = is_supervisor and is_main_office
        queue_city_id = None if has_global_scope else row["city_id"]

        return {
            "agent_profile_id": row["agent_profile_id"],
            "entity_id": row["entity_id"],
            "entity_location_id": row["entity_location_id"],
            "entity_code": row["entity_code"],
            "region": row["region"],
            "city_id": row["city_id"],
            "queue_city_id": queue_city_id,
            "is_main_office": is_main_office,
            "role_code": role_code,
            "is_supervisor": is_supervisor,
            "has_global_scope": has_global_scope,
        }

    # ============================================================
    # CREATE
    # ============================================================

    @staticmethod
    async def create_inspection(
        conn, user_id: UUID,
        license_id: UUID, company_id: UUID,
        notes: Optional[str] = None,
        mission_id: Optional[UUID] = None,
        zone_id: Optional[UUID] = None,
    ) -> Dict:
        """Create a new field inspection.

        M1: the licence must be in the agent's jurisdiction (municipal
        entities: own city) and a mission, when given, must be today's
        planned / running mission of the agent's own entity and site, with
        the agent assigned to it.
        """
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        # Verify license exists and belongs to the company
        license_row = await conn.fetchrow("""
            SELECT id, company_id, status, fiscal_year, city_id
            FROM commercial_licenses
            WHERE id = $1
        """, license_id)

        if not license_row:
            raise ValueError(f"License {license_id} not found")

        if license_row["company_id"] != company_id:
            raise ValueError("License does not belong to this company")

        ensure_jurisdiction(ctx, license_row["city_id"])

        if mission_id:
            await InspectionService._ensure_mission_usable(
                conn, ctx, user_id, mission_id,
            )

        # Resolve zone_id from company if not provided
        if not zone_id:
            zone_id = await conn.fetchval(
                "SELECT zone_id FROM companies WHERE id = $1", company_id,
            )

        # Snapshot obligations at inspection time (recomputed live at
        # completion, M2).
        obl_stats = await InspectionService.obligation_stats(conn, license_id, user_id)

        inspection_data = {
            "agent_id": user_id,
            "agent_profile_id": ctx["agent_profile_id"],
            "entity_id": ctx["entity_id"],
            "entity_location_id": ctx["entity_location_id"],
            "license_id": license_id,
            "company_id": company_id,
            "notes": notes,
            "unpaid_obligations_count": obl_stats["unpaid"],
            "unpaid_obligations_amount": obl_stats["unpaid_amount"],
            "total_obligations_count": obl_stats["total"],
        }
        if mission_id:
            inspection_data["mission_id"] = mission_id
        if zone_id:
            inspection_data["zone_id"] = zone_id

        inspection = await InspectionRepository.create(conn, inspection_data)

        # Auto-transition: agent assigned→active + mission planned→in_progress
        if mission_id:
            await conn.execute("""
                UPDATE field_mission_agents
                SET status = 'active', started_at = COALESCE(started_at, NOW())
                WHERE mission_id = $1 AND agent_id = $2 AND status = 'assigned'
            """, mission_id, user_id)

            await conn.execute("""
                UPDATE field_missions
                SET status = 'in_progress', started_at = COALESCE(started_at, NOW())
                WHERE id = $1 AND status = 'planned'
            """, mission_id)

        return await InspectionRepository.get_by_id(conn, inspection["id"])

    @staticmethod
    async def obligation_stats(conn, license_id: UUID, user_id: UUID) -> Dict:
        """Debt of the licence as seen by the agent: only the obligations of
        the agent's own entity (national agents never judge another entity's
        debt; non-OMS users keep the whole licence).

        Unpaid = pending / overdue, plus obligations inside an instalment
        plan (status 'selected') whose plan has an overdue tranche (L3).
        An obligation being paid (payment_pending, e.g. collected during the
        visit) or paid is not unpaid.
        """
        obls = await conn.fetch("""
            SELECT lo.id, lo.status, lo.fee_type, lo.ministry_id,
                   lo.amount + lo.penalty_amount - COALESCE(lo.amount_paid, 0) AS due,
                   EXISTS (
                       SELECT 1
                       FROM license_payment_plans p
                       JOIN license_payment_installments i ON i.plan_id = p.id
                       WHERE p.license_id = lo.license_id
                         AND p.status IN ('active', 'defaulted')
                         AND lo.id = ANY(p.obligation_ids)
                         AND i.status = 'overdue'
                   ) AS plan_overdue
            FROM license_obligations lo
            WHERE lo.license_id = $1
        """, license_id)
        scope = await agent_obligation_scope(conn, user_id)
        if scope is not None:
            out = {f["id"] for f in obligations_out_of_scope(
                [dict(o) for o in obls], scope)}
            obls = [o for o in obls if str(o["id"]) not in out]
        unpaid = [
            o for o in obls
            if o["status"] in ("pending", "overdue")
            or (o["status"] == "selected" and o["plan_overdue"])
        ]
        return {
            "total": len(obls),
            "unpaid": len(unpaid),
            "unpaid_amount": sum(
                (max(Decimal(str(o["due"])), Decimal("0")) for o in unpaid), Decimal("0"),
            ),
        }

    @staticmethod
    async def _ensure_mission_usable(conn, ctx: Dict, user_id: UUID, mission_id: UUID) -> None:
        """A mission may only be used by an assigned agent of the same entity
        and site, on its date, while planned or in progress."""
        mission = await conn.fetchrow("""
            SELECT fm.entity_id, fm.entity_location_id, fm.status, fm.mission_date,
                   EXISTS (
                       SELECT 1 FROM field_mission_agents fma
                       WHERE fma.mission_id = fm.id AND fma.agent_id = $2
                         AND fma.status IN ('assigned', 'active')
                   ) AS is_member
            FROM field_missions fm
            WHERE fm.id = $1
        """, mission_id, user_id)
        if not mission:
            raise FieldError("MISSION_NOT_FOUND")
        if str(mission["entity_id"]) != str(ctx["entity_id"]):
            raise FieldScopeError("OTHER_ENTITY")
        if str(mission["entity_location_id"]) != str(ctx["entity_location_id"]):
            raise FieldScopeError("OTHER_SITE")
        if not mission["is_member"]:
            raise FieldScopeError("MISSION_NOT_ASSIGNED")
        if (mission["status"] not in ("planned", "in_progress")
                or mission["mission_date"] != date.today()):
            raise FieldError("MISSION_NOT_ACTIVE")

    # ============================================================
    # UPDATE
    # ============================================================

    @staticmethod
    async def update_inspection(
        conn, inspection_id: UUID, user_id: UUID, data: Dict,
    ) -> Dict:
        """Update inspection (photos, GPS, notes, activity check)."""
        inspection = await InspectionRepository.get_by_id(conn, inspection_id)
        if not inspection:
            raise ValueError(f"Inspection {inspection_id} not found")

        if inspection["agent_id"] != user_id:
            raise ValueError("Cannot update another agent's inspection")

        if inspection["status"] != "in_progress":
            raise ValueError(
                f"Cannot update inspection in status '{inspection['status']}'"
            )

        from app.modules.inspections.services.field_evidence_service import (
            FieldEvidenceService,
        )

        # M3: photos are uploaded as files (POST /photos) by the server only;
        # a client-supplied URL list is refused, never stored.
        if data.get("photos") is not None:
            raise FieldError("EVIDENCE_URL_NOT_ALLOWED")
        data.pop("photos", None)

        now = datetime.now(timezone.utc)
        gps_sent = any(k in data for k in ("gps_latitude", "gps_longitude"))
        gps = FieldEvidenceService.gps_columns(data, now) if gps_sent else {}
        for k in ("gps_latitude", "gps_longitude", "gps_accuracy", "gps_captured_at"):
            data.pop(k, None)
        data.update(gps)

        # OWASP A08: a signature is hashed (signature + agent + server time)
        # for tamper detection. The hash has its own columns: it used to be
        # appended to notes, which complete(notes) then erased (M2). M3: the
        # signature is also stored as a file with the SHA-256 of its bytes.
        if "agent_signature" in data and data["agent_signature"]:
            data["signature_hash"] = signature_hash(
                data["agent_signature"], user_id, now,
            )
            data["signature_signed_at"] = now
            data.update(await FieldEvidenceService.store_signature(
                conn, inspection, user_id, data["agent_signature"],
            ))

        updated = await InspectionRepository.update(conn, inspection_id, data)
        if gps:
            await FieldEvidenceService.evaluate_location(conn, inspection_id, capture=False)
            updated = await InspectionRepository.get_by_id(conn, inspection_id)
        return updated

    # ============================================================
    # COMPLETE (conforme)
    # ============================================================

    @staticmethod
    async def complete_inspection(
        conn, inspection_id: UUID, user_id: UUID,
        notes: Optional[str] = None,
    ) -> Dict:
        """Complete an inspection as conforme."""
        await conn.execute(
            "SELECT 1 FROM field_inspections WHERE id = $1 FOR UPDATE", inspection_id,
        )
        inspection = await InspectionRepository.get_by_id(conn, inspection_id)
        if not inspection:
            raise ValueError(f"Inspection {inspection_id} not found")

        if inspection["agent_id"] != user_id:
            raise ValueError("Cannot complete another agent's inspection")

        if inspection["status"] != "in_progress":
            raise ValueError(
                f"Cannot complete inspection in status '{inspection['status']}'"
            )

        # Fix M2: Require activity_conforme to be set before completing
        if inspection.get("activity_conforme") is None:
            raise ValueError(
                "Cannot complete inspection: activity conformity check "
                "has not been performed. Set activity_conforme first."
            )

        # Result from the LIVE state of the licence (M2), not the snapshot
        # taken at creation: obligations paid or collected during the visit
        # no longer count, an overdue instalment does.
        live = await InspectionService.obligation_stats(
            conn, inspection["license_id"], inspection["agent_id"],
        )
        result = completion_result(inspection["activity_conforme"], live["unpaid"])

        # M3: a non-compliant outcome needs photographic evidence; the
        # company position is captured at this first verified visit.
        from app.modules.inspections.services.field_evidence_service import (
            FieldEvidenceService,
        )
        if result == "non_conforme":
            await FieldEvidenceService.require_photo(conn, inspection_id, "non_conforme")
        await FieldEvidenceService.evaluate_location(conn, inspection_id, capture=True)

        update_data = {
            "status": "completed",
            "result": result,
            "unpaid_obligations_count": live["unpaid"],
            "unpaid_obligations_amount": live["unpaid_amount"],
            "total_obligations_count": live["total"],
        }
        if notes:
            update_data["notes"] = notes

        updated = await InspectionRepository.update(
            conn, inspection_id, update_data
        )

        # Generate PDF + emit event with attachment
        try:
            from app.core.events import EventBus, EventType
            from app.modules.inspections.services.inspection_pdf_service import (
                inspection_pdf_service,
            )

            # Get company owner for notification
            owner = await conn.fetchrow("""
                SELECT u.email, u.full_name, u.phone_number, u.preferred_language
                FROM user_company_roles ucr
                JOIN users u ON u.id = ucr.user_id
                WHERE ucr.company_id = $1
                  AND ucr.role = 'company_owner' AND ucr.is_active = true
                LIMIT 1
            """, inspection["company_id"])

            # Generate PDF report as attachment
            attachments = []
            try:
                lang = owner["preferred_language"] if owner else "es"
                pdf_bytes = await inspection_pdf_service.generate_inspection_report(
                    conn, str(inspection_id), lang,
                )
                attachments.append((
                    f"inspection-{str(inspection_id)[:8]}.pdf",
                    pdf_bytes,
                    "application/pdf",
                ))
            except Exception as pdf_err:
                logger.warning(f"Inspection PDF generation failed: {pdf_err}")

            EventBus.publish_nowait(EventType.INSPECTION_COMPLETED, {
                "inspection_id": str(inspection_id),
                "company_name": inspection.get("company_name"),
                "company_nif": inspection.get("company_nif"),
                "result": result,
                "inspection_date": str(inspection["inspection_date"]),
                "agent_name": inspection.get("agent_name"),
                "user_id": str(user_id),
                "user_email": owner["email"] if owner else None,
                "user_phone": owner["phone_number"] if owner else None,
                "user_name": owner["full_name"] if owner else None,
                "preferred_language": owner["preferred_language"] if owner else "es",
                "attachments": attachments if attachments else None,
            })
        except Exception as e:
            logger.warning(f"INSPECTION_COMPLETED event emission failed: {e}")

        # OWASP A09: Audit trail
        await _log_audit(conn, user_id, "INSPECTION_COMPLETED", "field_inspection",
                         str(inspection_id), {"result": result,
                         "company": inspection.get("company_name")})

        logger.info(
            f"Inspection {inspection_id} completed: {result} "
            f"by agent {user_id}"
        )
        return updated

    # ============================================================
    # MISE EN DEMEURE
    # ============================================================

    @staticmethod
    async def issue_mise_en_demeure(
        conn, inspection_id: UUID, user_id: UUID,
        obligation_ids: List[UUID],
        deadline_hours: int = 72,
        notes: Optional[str] = None,
    ) -> Dict:
        """Issue a mise en demeure (formal notice)."""
        inspection = await InspectionRepository.get_by_id(conn, inspection_id)
        if not inspection:
            raise ValueError(f"Inspection {inspection_id} not found")

        if inspection["agent_id"] != user_id:
            raise ValueError("Cannot issue MED on another agent's inspection")

        if inspection["status"] != "in_progress":
            raise ValueError(
                f"Cannot issue MED on inspection in status '{inspection['status']}'"
            )

        # Verify obligations exist and are unpaid
        obls = await conn.fetch("""
            SELECT id, status, amount, penalty_amount
            FROM license_obligations
            WHERE id = ANY($1::uuid[])
              AND license_id = $2
        """, obligation_ids, inspection["license_id"])

        if len(obls) != len(obligation_ids):
            raise ValueError("Some obligation IDs are invalid")

        unpayable = [
            o for o in obls
            if o["status"] not in ("pending", "overdue")
        ]
        if unpayable:
            raise ValueError(
                f"Obligations must be pending/overdue, found: "
                f"{[str(o['id']) for o in unpayable]}"
            )

        # A formal notice only covers the agent's own entity's debts.
        obls_scope = await conn.fetch("""
            SELECT id, fee_type, ministry_id FROM license_obligations
            WHERE id = ANY($1::uuid[])
        """, obligation_ids)
        if obligations_out_of_scope(
            [dict(o) for o in obls_scope],
            await agent_obligation_scope(conn, user_id),
        ):
            raise FieldScopeError("OBLIGATIONS_OUT_OF_SCOPE")

        from app.modules.inspections.services.field_evidence_service import (
            FieldEvidenceService,
        )
        await FieldEvidenceService.require_photo(conn, inspection_id, "mise_en_demeure")
        await FieldEvidenceService.evaluate_location(conn, inspection_id, capture=True)

        deadline = datetime.now(timezone.utc) + timedelta(hours=deadline_hours)

        update_data = {
            "status": "mise_en_demeure",
            "result": "non_conforme",
            "mise_en_demeure_issued": True,
            "mise_en_demeure_deadline": deadline,
            "mise_en_demeure_obligations": json.dumps([str(oid) for oid in obligation_ids]),
        }
        if notes:
            update_data["notes"] = notes

        updated = await InspectionRepository.update(
            conn, inspection_id, update_data
        )

        # Fix M6: Get company owner via user_company_roles (no owner_id column)
        owner = await conn.fetchrow("""
            SELECT u.email, u.full_name, u.phone_number, u.preferred_language
            FROM user_company_roles ucr
            JOIN users u ON u.id = ucr.user_id
            WHERE ucr.company_id = $1
              AND ucr.role = 'company_owner'
              AND ucr.is_active = true
            LIMIT 1
        """, inspection["company_id"])

        total_unpaid = sum(
            (o["amount"] or 0) + (o["penalty_amount"] or 0) for o in obls
        )

        # Generate MED PDF + emit event with attachment
        try:
            from app.core.events import EventBus, EventType
            from app.modules.inspections.services.inspection_pdf_service import (
                inspection_pdf_service,
            )

            attachments = []
            try:
                lang = owner["preferred_language"] if owner else "es"
                pdf_bytes = await inspection_pdf_service.generate_med_pdf(
                    conn, str(inspection_id), lang,
                )
                attachments.append((
                    f"mise-en-demeure-{str(inspection_id)[:8]}.pdf",
                    pdf_bytes,
                    "application/pdf",
                ))
                # Store in Firebase + vault
                try:
                    from app.modules.documents.services.storage_service import storage_service
                    from app.modules.user_documents.services.vault_registry import register_document_in_vault
                    med_filename = f"mise-en-demeure-{str(inspection_id)[:8]}.pdf"
                    med_url = await storage_service.upload_bytes(
                        pdf_bytes, f"inspections/{inspection_id}/{med_filename}",
                        content_type="application/pdf",
                    )
                    if med_url and owner:
                        company_id = inspection.get("company_id")
                        owner_id = await conn.fetchval(
                            "SELECT user_id FROM user_company_roles WHERE company_id = $1 AND role = 'company_owner' LIMIT 1",
                            company_id,
                        ) if company_id else None
                        if owner_id:
                            await register_document_in_vault(
                                conn, user_id=owner_id,
                                file_path=med_url, file_name=med_filename,
                                document_type="MISE_EN_DEMEURE", document_category="inspections",
                                holder_name=inspection.get("company_name"),
                            )
                except Exception as vault_err:
                    logger.warning(f"MED vault storage failed: {vault_err}")
            except Exception as pdf_err:
                logger.warning(f"MED PDF generation failed: {pdf_err}")

            EventBus.publish_nowait(EventType.MISE_EN_DEMEURE_ISSUED, {
                "inspection_id": str(inspection_id),
                "company_name": inspection.get("company_name"),
                "company_nif": inspection.get("company_nif"),
                "unpaid_amount": float(total_unpaid),
                "deadline": deadline.isoformat(),
                "obligations_list": ", ".join(
                    f"{o['amount']} XAF" for o in obls
                ),
                "user_email": owner["email"] if owner else None,
                "user_phone": owner["phone_number"] if owner else None,
                "user_name": owner["full_name"] if owner else None,
                "preferred_language": (
                    owner["preferred_language"] if owner else "es"
                ),
                "attachments": attachments if attachments else None,
            })
        except Exception as e:
            logger.warning(f"MISE_EN_DEMEURE event emission failed: {e}")

        await _log_audit(conn, user_id, "MISE_EN_DEMEURE_ISSUED", "field_inspection",
                         str(inspection_id), {"deadline": deadline.isoformat(),
                         "amount": float(total_unpaid),
                         "company": inspection.get("company_name")})

        logger.info(
            f"MED issued on inspection {inspection_id}, deadline: {deadline}"
        )
        return updated

    # ============================================================
    # SEAL
    # ============================================================

    @staticmethod
    async def propose_seal(
        conn, inspection_id: UUID, user_id: UUID,
        reason: str,
        notes: Optional[str] = None,
        photo: Optional[str] = None,
    ) -> Dict:
        """Propose sealing a business (requires supervisor approval).

        M1: a seal for non-payment rests on THIS inspection's own formal
        notice — expired, not settled, with obligations still unpaid — never
        on "any notice of the company". The row is locked so a concurrent
        payment settlement cannot interleave. seal_applied is only set on
        approval.
        """
        locked = await conn.fetchrow(
            "SELECT id FROM field_inspections WHERE id = $1 FOR UPDATE",
            inspection_id,
        )
        if not locked:
            raise ValueError(f"Inspection {inspection_id} not found")
        inspection = await InspectionRepository.get_by_id(conn, inspection_id)

        if inspection["agent_id"] != user_id:
            raise ValueError("Cannot propose seal on another agent's inspection")

        if inspection["status"] not in ("in_progress", "mise_en_demeure"):
            raise ValueError(
                f"Cannot propose seal on inspection in status "
                f"'{inspection['status']}'"
            )

        if reason == "non_paiement_apres_med":
            await InspectionService._ensure_unpaid_expired_med(conn, inspection)

        # M3: the seal photo is the latest photo uploaded through the server
        # (client-supplied URLs refused); at least one photo is mandatory.
        from app.modules.inspections.services.field_evidence_service import (
            FieldEvidenceService,
        )
        if photo:
            raise FieldError("EVIDENCE_URL_NOT_ALLOWED")
        await FieldEvidenceService.require_photo(conn, inspection_id, "seal")
        await FieldEvidenceService.evaluate_location(conn, inspection_id, capture=True)
        photo = await conn.fetchval("""
            SELECT file_path FROM field_inspection_evidence
            WHERE inspection_id = $1 AND kind = 'photo' AND deleted_at IS NULL
            ORDER BY server_received_at DESC LIMIT 1
        """, inspection_id)

        updated = await conn.fetchrow("""
            UPDATE field_inspections
            SET status = 'seal_proposed', result = 'non_conforme',
                seal_reason = $2, seal_proposed_at = NOW(),
                seal_notes = COALESCE($3, seal_notes),
                seal_photo = COALESCE($4, seal_photo),
                seal_escalated_at = NULL,
                updated_at = NOW()
            WHERE id = $1 AND status IN ('in_progress', 'mise_en_demeure')
            RETURNING id
        """, inspection_id, reason, notes, photo)
        if not updated:
            raise FieldConflictError("SEAL_NOT_PENDING")
        updated = await InspectionRepository.get_by_id(conn, inspection_id)

        # Fix F1: Notify ALL supervisors of the entity (not single user)
        try:
            from app.core.events import EventBus, EventType

            # Fetch all supervisor emails for this entity
            supervisors = await conn.fetch("""
                SELECT u.id, u.email, u.full_name, u.phone_number, u.preferred_language
                FROM agent_profiles ap
                JOIN users u ON u.id = ap.user_id
                WHERE ap.entity_id = $1
                  AND ap.is_supervisor = true
                  AND ap.is_active = true
                  AND u.email IS NOT NULL
            """, inspection["entity_id"])

            if not supervisors:
                logger.warning(
                    f"SEAL_PROPOSED: No supervisors found for entity "
                    f"{inspection['entity_id']}"
                )

            # Emit one event per supervisor so each gets an email
            for sup in supervisors:
                EventBus.publish_nowait(EventType.SEAL_PROPOSED, {
                    "inspection_id": str(inspection_id),
                    "company_name": inspection.get("company_name"),
                    "company_nif": inspection.get("company_nif"),
                    "seal_reason": reason,
                    "agent_name": inspection.get("agent_name"),
                    "entity_id": str(inspection["entity_id"]),
                    "user_id": str(sup["id"]),
                    "user_email": sup["email"],
                    "user_phone": sup["phone_number"],
                    "user_name": sup["full_name"],
                    "preferred_language": sup["preferred_language"] or "es",
                })

            logger.info(
                f"SEAL_PROPOSED: Notified {len(supervisors)} supervisor(s) "
                f"for entity {inspection['entity_id']}"
            )
        except Exception as e:
            logger.warning(f"SEAL_PROPOSED event emission failed: {e}")

        await _log_audit(conn, user_id, "SEAL_PROPOSED", "field_inspection",
                         str(inspection_id), {"reason": reason,
                         "company": inspection.get("company_name")})

        logger.info(
            f"Seal proposed on inspection {inspection_id}: {reason}"
        )
        return updated

    @staticmethod
    async def _ensure_unpaid_expired_med(conn, inspection: Dict) -> None:
        """This inspection's own notice is issued, expired, not settled and
        still targets at least one unpaid obligation."""
        if inspection.get("med_settled_at"):
            raise FieldConflictError("MED_SETTLED")
        deadline = inspection.get("mise_en_demeure_deadline")
        if (not inspection.get("mise_en_demeure_issued")
                or inspection.get("status") not in ("mise_en_demeure", "seal_proposed")
                or deadline is None
                or deadline >= datetime.now(timezone.utc)):
            raise FieldError("SEAL_MED_REQUIRED")
        raw = inspection.get("mise_en_demeure_obligations")
        ids = json.loads(raw) if isinstance(raw, str) else (raw or [])
        unpaid = await conn.fetchval("""
            SELECT count(*) FROM license_obligations
            WHERE id = ANY($1::uuid[]) AND license_id = $2
              AND status <> ALL($3::text[])
        """, [UUID(str(i)) for i in ids], inspection["license_id"],
            list(PAID_OBLIGATION_STATES)) if ids else 0
        if not unpaid:
            raise FieldConflictError("MED_SETTLED")

    @staticmethod
    async def approve_seal(
        conn, inspection_id: UUID, supervisor_id: UUID,
        approved: bool,
        notes: Optional[str] = None,
    ) -> Dict:
        """Supervisor approves or rejects a seal proposal.

        M1: scope by entity AND site; no self-decision; canonical lock order
        (commercial_licenses → field_inspections) then a conditional update,
        so a decision taken twice, or racing a payment settlement, is refused
        (409). An approval suspends the concerned licence only — the company
        stays active (decision 2026-12-18).
        """
        ctx = await InspectionService.resolve_inspector_context(
            conn, supervisor_id
        )

        if not ctx["is_supervisor"]:
            raise ValueError("Only supervisors can approve/reject seals")

        head = await conn.fetchrow(
            "SELECT license_id FROM field_inspections WHERE id = $1",
            inspection_id,
        )
        if not head:
            raise ValueError(f"Inspection {inspection_id} not found")

        licence = await conn.fetchrow(
            "SELECT id, status FROM commercial_licenses WHERE id = $1 FOR UPDATE",
            head["license_id"],
        )
        await conn.fetchrow(
            "SELECT id FROM field_inspections WHERE id = $1 FOR UPDATE",
            inspection_id,
        )
        inspection = await InspectionRepository.get_by_id(conn, inspection_id)

        ensure_in_scope(ctx, inspection["entity_id"], inspection["entity_location_id"])

        if str(inspection["agent_id"]) == str(supervisor_id):
            raise FieldScopeError("SEAL_SELF_APPROVAL")

        if inspection["status"] != "seal_proposed":
            raise FieldConflictError("SEAL_NOT_PENDING")

        if approved:
            if inspection.get("seal_reason") == "non_paiement_apres_med":
                await InspectionService._ensure_unpaid_expired_med(conn, inspection)

            previous_status = licence["status"] if licence else None
            done = await conn.fetchrow("""
                UPDATE field_inspections
                SET status = 'seal_approved', seal_applied = true,
                    seal_approved_by = $2, seal_approved_at = NOW(),
                    seal_license_previous_status = $3,
                    updated_at = NOW()
                WHERE id = $1 AND status = 'seal_proposed'
                RETURNING id
            """, inspection_id, supervisor_id, previous_status)
            if not done:
                raise FieldConflictError("SEAL_NOT_PENDING")
            update_data: Dict = {}

            # Suspend the concerned licence only (never the whole company).
            suspended = await conn.fetchrow("""
                UPDATE commercial_licenses
                SET status = 'suspended', updated_at = NOW()
                WHERE id = $1 AND status NOT IN ('closed', 'suspended')
                RETURNING id
            """, inspection["license_id"])
            await conn.execute("""
                INSERT INTO license_compliance_events (
                    license_id, event_type, event_data, triggered_by, created_at
                ) VALUES ($1, 'license_suspended', $2::jsonb, $3, NOW())
            """, inspection["license_id"], json.dumps({
                "source": "field_seal",
                "inspection_id": str(inspection_id),
                "seal_reason": inspection.get("seal_reason"),
                "previous_status": previous_status,
                "suspended": bool(suspended),
            }), supervisor_id)

            # Generate seal PV PDF + emit event with attachment + notify owner
            try:
                from app.core.events import EventBus, EventType
                from app.modules.inspections.services.inspection_pdf_service import (
                    inspection_pdf_service,
                )

                # Get company owner for notification
                owner = await conn.fetchrow("""
                    SELECT u.email, u.full_name, u.phone_number, u.preferred_language
                    FROM user_company_roles ucr
                    JOIN users u ON u.id = ucr.user_id
                    WHERE ucr.company_id = $1
                      AND ucr.role = 'company_owner' AND ucr.is_active = true
                    LIMIT 1
                """, inspection["company_id"])

                attachments = []
                try:
                    lang = owner["preferred_language"] if owner else "es"
                    pdf_bytes = await inspection_pdf_service.generate_seal_pdf(
                        conn, str(inspection_id), lang,
                    )
                    attachments.append((
                        f"pv-scelle-{str(inspection_id)[:8]}.pdf",
                        pdf_bytes,
                        "application/pdf",
                    ))
                    # Store in Firebase + vault
                    try:
                        from app.modules.documents.services.storage_service import storage_service
                        from app.modules.user_documents.services.vault_registry import register_document_in_vault
                        seal_filename = f"pv-scelle-{str(inspection_id)[:8]}.pdf"
                        seal_url = await storage_service.upload_bytes(
                            pdf_bytes, f"inspections/{inspection_id}/{seal_filename}",
                            content_type="application/pdf",
                        )
                        if seal_url:
                            owner_id = await conn.fetchval(
                                "SELECT user_id FROM user_company_roles WHERE company_id = $1 AND role = 'company_owner' LIMIT 1",
                                inspection["company_id"],
                            ) if inspection.get("company_id") else None
                            if owner_id:
                                await register_document_in_vault(
                                    conn, user_id=owner_id,
                                    file_path=seal_url, file_name=seal_filename,
                                    document_type="SEAL_ORDER", document_category="inspections",
                                    holder_name=inspection.get("company_name"),
                                )
                    except Exception as vault_err:
                        logger.warning(f"Seal vault storage failed: {vault_err}")
                except Exception as pdf_err:
                    logger.warning(f"Seal PDF generation failed: {pdf_err}")

                EventBus.publish_nowait(EventType.SEAL_APPROVED, {
                    "inspection_id": str(inspection_id),
                    "company_name": inspection.get("company_name"),
                    "company_nif": inspection.get("company_nif"),
                    "seal_reason": inspection.get("seal_reason"),
                    "unpaid_amount": float(inspection.get("unpaid_obligations_amount", 0)),
                    "user_id": str(supervisor_id),
                    "user_email": owner["email"] if owner else None,
                    "user_phone": owner["phone_number"] if owner else None,
                    "user_name": owner["full_name"] if owner else None,
                    "preferred_language": owner["preferred_language"] if owner else "es",
                    "attachments": attachments if attachments else None,
                })
            except Exception as e:
                logger.warning(f"SEAL_APPROVED event emission failed: {e}")

            await _log_audit(conn, supervisor_id, "SEAL_APPROVED", "field_inspection",
                             str(inspection_id), {"company": inspection.get("company_name"),
                             "reason": inspection.get("seal_reason")})

            logger.info(
                f"Seal APPROVED on inspection {inspection_id} "
                f"by supervisor {supervisor_id}"
            )
        else:
            done = await conn.fetchrow("""
                UPDATE field_inspections
                SET status = 'seal_rejected', seal_applied = false,
                    seal_rejection_reason = $3,
                    seal_approved_by = $2, seal_approved_at = NOW(),
                    updated_at = NOW()
                WHERE id = $1 AND status = 'seal_proposed'
                RETURNING id
            """, inspection_id, supervisor_id, notes)
            if not done:
                raise FieldConflictError("SEAL_NOT_PENDING")
            update_data = {}

            await _log_audit(conn, supervisor_id, "SEAL_REJECTED", "field_inspection",
                             str(inspection_id), {"reason": notes,
                             "company": inspection.get("company_name")})

            # The proposing agent learns the decision (was silent before).
            try:
                from app.core.events import EventBus, EventType
                agent = await conn.fetchrow("""
                    SELECT email, full_name, phone_number, preferred_language
                    FROM users WHERE id = $1
                """, inspection["agent_id"])
                if agent:
                    EventBus.publish_nowait(EventType.SEAL_REJECTED, {
                        # metadata reaches the template context and the push
                        # data (deep link to the inspection on the agent app)
                        "metadata": {
                            "inspection_id": str(inspection_id),
                            "company_name": inspection.get("company_name") or "-",
                        },
                        "reason": notes or "-",
                        "user_id": str(inspection["agent_id"]),
                        "user_email": agent["email"],
                        "user_phone": agent["phone_number"],
                        "user_name": agent["full_name"],
                        "preferred_language": agent["preferred_language"] or "es",
                    })
            except Exception as e:
                logger.warning(f"SEAL_REJECTED event emission failed: {e}")

            logger.info(
                f"Seal REJECTED on inspection {inspection_id} "
                f"by supervisor {supervisor_id}: {notes}"
            )

        if notes:
            # Fix m6: Truncate seal_notes to prevent unbounded growth
            existing = (inspection.get("seal_notes") or "").strip()
            new_note = f"\n[Supervisor] {notes}"
            combined = (existing + new_note).strip()
            update_data["seal_notes"] = combined[:MAX_SEAL_NOTES_LENGTH]

        return await InspectionRepository.update(
            conn, inspection_id, update_data
        )

    # ============================================================
    # SUPERVISOR DASHBOARD
    # ============================================================

    # ============================================================
    # CANCEL (M2)
    # ============================================================

    LIVE_FIELD_PAYMENT_SQL = """
        SELECT 1 FROM service_payments
        WHERE field_inspection_id = $1 AND collection_type = 'field'
          AND workflow_status::text NOT IN (
              'rejected_by_agent', 'expired', 'cancelled_by_user', 'cancelled_by_agent')
        LIMIT 1
    """

    @staticmethod
    async def cancel_inspection(
        conn, inspection_id: UUID, user_id: UUID, reason: Optional[str] = None,
    ) -> Dict:
        """Cancel an inspection opened by mistake or abandoned.

        - The agent who opened it: while in progress, nothing collected, no
          formal notice, no seal.
        - A supervisor in scope (entity + site): also after a formal notice
          (the notice is withdrawn), always with a reason.
        Never with a live field payment, never once a seal was proposed or
        decided (the seal decision is the exit), never when closed.
        The (agent, company, day) slot is freed: the inspection can be
        recreated the same day (partial unique index, migration 350).
        """
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)
        head = await conn.fetchrow(
            "SELECT license_id FROM field_inspections WHERE id = $1", inspection_id,
        )
        if not head:
            raise FieldError("INSPECTION_NOT_FOUND")
        # Canonical lock order: licence → inspection.
        await conn.fetchval(
            "SELECT id FROM commercial_licenses WHERE id = $1 FOR UPDATE",
            head["license_id"],
        )
        await conn.fetchval(
            "SELECT id FROM field_inspections WHERE id = $1 FOR UPDATE", inspection_id,
        )
        insp = await InspectionRepository.get_by_id(conn, inspection_id)

        is_owner = str(insp["agent_id"]) == str(user_id)
        is_supervisor = bool(ctx["is_supervisor"])
        if not is_owner and not is_supervisor:
            raise FieldScopeError("INSPECTION_NOT_OWNER")
        ensure_in_scope(ctx, insp["entity_id"], insp["entity_location_id"])

        if insp["status"] not in ("in_progress", "mise_en_demeure"):
            raise FieldConflictError("INSPECTION_NOT_CANCELLABLE")
        if insp.get("payment_collected") or await conn.fetchval(
            InspectionService.LIVE_FIELD_PAYMENT_SQL, inspection_id,
        ):
            raise FieldConflictError("INSPECTION_HAS_PAYMENT")
        if insp["status"] == "mise_en_demeure" and not is_supervisor:
            raise FieldScopeError("INSPECTION_CANCEL_SUPERVISOR")

        reason = (reason or "").strip()
        if (not is_owner or insp["status"] == "mise_en_demeure") and len(reason) < 10:
            raise FieldError("REASON_REQUIRED")

        done = await conn.fetchrow("""
            UPDATE field_inspections
            SET status = 'cancelled',
                cancelled_at = NOW(), cancelled_by = $2,
                cancellation_reason = $3,
                mise_en_demeure_issued = CASE
                    WHEN status = 'mise_en_demeure' THEN false
                    ELSE mise_en_demeure_issued END,
                updated_at = NOW()
            WHERE id = $1 AND status IN ('in_progress', 'mise_en_demeure')
            RETURNING id
        """, inspection_id, user_id, reason[:500] or None)
        if not done:
            raise FieldConflictError("INSPECTION_NOT_CANCELLABLE")

        if insp.get("mission_id"):
            from app.modules.inspections.repositories.mission_repository import (
                MissionRepository,
            )
            await MissionRepository.update_agent_actual_inspections(
                conn, insp["mission_id"],
            )

        await _log_audit(conn, user_id, "INSPECTION_CANCELLED", "field_inspection",
                         str(inspection_id), {
                             "by": "agent" if is_owner else "supervisor",
                             "previous_status": insp["status"],
                             "reason": reason or None,
                             "company": insp.get("company_name"),
                         })
        return await InspectionRepository.get_by_id(conn, inspection_id)

    # ============================================================
    # SEAL LIFT (M2)
    # ============================================================

    @staticmethod
    async def _med_unpaid_count(conn, inspection: Dict) -> int:
        raw = inspection.get("mise_en_demeure_obligations")
        ids = json.loads(raw) if isinstance(raw, str) else (raw or [])
        if not ids:
            return 0
        return await conn.fetchval("""
            SELECT count(*) FROM license_obligations
            WHERE id = ANY($1::uuid[]) AND license_id = $2
              AND status <> ALL($3::text[])
        """, [UUID(str(i)) for i in ids], inspection["license_id"],
            list(PAID_OBLIGATION_STATES))

    @staticmethod
    async def lift_seal(
        conn, inspection_id: UUID, supervisor_id: UUID, reason: Optional[str] = None,
    ) -> Dict:
        """Lift an approved seal (supervisor in scope).

        Allowed when the debt behind a non-payment seal is settled (the
        formal notice obligations are paid); otherwise — or for a seal on
        another ground — a written justification (>= 10 chars) is required.
        The licence gets back the status it had before the seal, then is
        recomputed (L6 statuses), unless another approved seal still holds
        it. The inspection keeps status 'seal_approved' with seal_lifted_*
        set; the public registry shows the seal as closed.
        """
        from app.modules.fiscal_services.services.license_service import LicenseService

        ctx = await InspectionService.resolve_inspector_context(conn, supervisor_id)
        if not ctx["is_supervisor"]:
            raise FieldScopeError("INSPECTION_NOT_OWNER")
        head = await conn.fetchrow(
            "SELECT license_id FROM field_inspections WHERE id = $1", inspection_id,
        )
        if not head:
            raise FieldError("INSPECTION_NOT_FOUND")
        licence = await conn.fetchrow(
            "SELECT id, status FROM commercial_licenses WHERE id = $1 FOR UPDATE",
            head["license_id"],
        )
        await conn.fetchval(
            "SELECT id FROM field_inspections WHERE id = $1 FOR UPDATE", inspection_id,
        )
        insp = await InspectionRepository.get_by_id(conn, inspection_id)
        ensure_in_scope(ctx, insp["entity_id"], insp["entity_location_id"])

        if insp["status"] != "seal_approved" or insp.get("seal_lifted_at"):
            raise FieldConflictError("SEAL_NOT_APPLIED")

        settled = (
            insp.get("seal_reason") == "non_paiement_apres_med"
            and bool(insp.get("mise_en_demeure_obligations"))
            and await InspectionService._med_unpaid_count(conn, insp) == 0
        )
        reason = (reason or "").strip()
        if not settled and len(reason) < 10:
            raise FieldError("SEAL_LIFT_REASON_REQUIRED")

        done = await conn.fetchrow("""
            UPDATE field_inspections
            SET seal_applied = false, seal_lifted_at = NOW(),
                seal_lifted_by = $2, seal_lift_reason = $3, updated_at = NOW()
            WHERE id = $1 AND status = 'seal_approved' AND seal_lifted_at IS NULL
            RETURNING id
        """, inspection_id, supervisor_id,
            reason or "Deuda del requerimiento saldada")
        if not done:
            raise FieldConflictError("SEAL_NOT_APPLIED")

        other_seal = await conn.fetchval("""
            SELECT 1 FROM field_inspections
            WHERE license_id = $1 AND id <> $2
              AND status = 'seal_approved' AND seal_lifted_at IS NULL
            LIMIT 1
        """, insp["license_id"], inspection_id)

        previous = insp.get("seal_license_previous_status") or "open"
        restored = None
        if (licence and licence["status"] == "suspended" and not other_seal
                and previous not in ("suspended", "closed")):
            await conn.execute("""
                UPDATE commercial_licenses SET status = $2, updated_at = NOW()
                WHERE id = $1 AND status = 'suspended'
            """, insp["license_id"], previous)
            counters = await LicenseService.update_license_counters(
                conn, insp["license_id"], supervisor_id,
            )
            restored = (counters or {}).get("status") or previous

        await conn.execute("""
            INSERT INTO license_compliance_events (
                license_id, event_type, event_data, triggered_by, created_at
            ) VALUES ($1, 'license_reactivated', $2::jsonb, $3, NOW())
        """, insp["license_id"], json.dumps({
            "source": "field_seal_lift",
            "inspection_id": str(inspection_id),
            "settled": settled,
            "reason": reason or None,
            "restored_status": restored,
            "kept_suspended_by_other_seal": bool(other_seal),
        }), supervisor_id)

        await _log_audit(conn, supervisor_id, "SEAL_LIFTED", "field_inspection",
                         str(inspection_id), {
                             "settled": settled, "reason": reason or None,
                             "restored_status": restored,
                             "company": insp.get("company_name"),
                         })

        try:
            from app.core.events import EventBus, EventType
            owner = await conn.fetchrow("""
                SELECT u.id, u.email, u.full_name, u.phone_number, u.preferred_language
                FROM user_company_roles ucr
                JOIN users u ON u.id = ucr.user_id
                WHERE ucr.company_id = $1
                  AND ucr.role = 'company_owner' AND ucr.is_active = true
                LIMIT 1
            """, insp["company_id"])
            if owner:
                EventBus.publish_nowait(EventType.SEAL_LIFTED, {
                    "inspection_id": str(inspection_id),
                    "company_name": insp.get("company_name"),
                    "reason": reason or "Deuda saldada",
                    "user_id": str(owner["id"]),
                    "user_email": owner["email"],
                    "user_phone": owner["phone_number"],
                    "user_name": owner["full_name"],
                    "preferred_language": owner["preferred_language"] or "es",
                })
        except Exception as e:
            logger.warning(f"SEAL_LIFTED event emission failed: {e}")

        return await InspectionRepository.get_by_id(conn, inspection_id)

    @staticmethod
    async def get_supervisor_dashboard(
        conn, user_id: UUID,
        entity_location_id: Optional[UUID] = None,
    ) -> Dict:
        """Get supervisor inspection dashboard data.

        If entity_location_id is provided, scopes stats to that site.
        Non-main-office supervisors are auto-scoped to their own location.
        """
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        if not ctx["is_supervisor"]:
            raise ValueError("Dashboard is supervisor-only")

        entity_id = ctx["entity_id"]

        # One scope rule (field_scope): site-bound supervisors only see their
        # site — KPIs, pending seals and recent inspections alike.
        site = location_filter(ctx, entity_location_id)

        # CTE-based dashboard: 1 query for all stats
        cte_data = await InspectionRepository.get_supervisor_dashboard_cte(
            conn, entity_id, entity_location_id=site,
        )

        # Sequential — asyncpg does NOT support concurrent queries on single connection
        pending_seals = await InspectionRepository.get_pending_seals(
            conn, entity_id, entity_location_id=site,
        )
        recent = await InspectionRepository.list_by_entity(
            conn, entity_id, page=1, page_size=10, entity_location_id=site,
        )
        recent_items = recent[0] if isinstance(recent, tuple) else recent

        return {
            "today": cte_data.get("today", {}),
            "week": cte_data.get("week", {}),
            "pending_seals": pending_seals,
            "overdue_med": cte_data.get("overdue_med", 0),
            "unreconciled_cash_amount": cte_data.get("cash_amount", Decimal("0")),
            "unreconciled_cash_count": cte_data.get("cash_count", 0),
            "recent_inspections": recent_items,
        }

    # ============================================================
    # CRON: escalate unanswered seal proposals (never approve)
    # ============================================================

    @staticmethod
    async def escalate_pending_seals(conn) -> int:
        """Seal proposals unanswered past FIELD_SEAL_ESCALATION_HOURS are
        escalated to the main office and the administrators. The status is
        NEVER changed: a seal is a sanction and needs a human decision
        (decision 2026-12-18 — replaces the 24 h auto-approval).

        Idempotent: one batch UPDATE marks seal_escalated_at, only rows
        marked by THIS run are notified.
        """
        hours = await conn.fetchval("""
            SELECT rule_value FROM system_rules
            WHERE rule_code = 'FIELD_SEAL_ESCALATION_HOURS' AND is_active = true
        """)
        try:
            hours = int(hours) if hours is not None else 24
        except (TypeError, ValueError):
            hours = 24

        rows = await conn.fetch("""
            UPDATE field_inspections fi
            SET seal_escalated_at = NOW()
            FROM companies c, users u, entities e, entity_locations el
            WHERE fi.status = 'seal_proposed'
              AND fi.seal_escalated_at IS NULL
              AND fi.seal_proposed_at < NOW() - make_interval(hours => $1::int)
              AND c.id = fi.company_id AND u.id = fi.agent_id
              AND e.id = fi.entity_id AND el.id = fi.entity_location_id
            RETURNING fi.id, fi.entity_id, fi.seal_reason, fi.seal_proposed_at,
                      c.legal_name AS company_name, u.full_name AS agent_name,
                      e.code AS entity_code, el.location_name
        """, hours)
        if not rows:
            return 0

        # Next level: main-office supervisors of the entity + administrators.
        recipients = await conn.fetch("""
            SELECT DISTINCT u.email, ap.entity_id
            FROM agent_profiles ap
            JOIN users u ON u.id = ap.user_id
            JOIN entity_locations el ON el.id = ap.entity_location_id
            WHERE ap.entity_id = ANY($1::uuid[])
              AND ap.is_supervisor AND ap.is_active AND el.is_main_office
              AND u.email IS NOT NULL AND u.status = 'active'
            UNION
            SELECT DISTINCT u.email, NULL::uuid
            FROM users u JOIN roles r ON r.id = u.role_id
            WHERE r.code IN ('admin', 'super_admin')
              AND u.email IS NOT NULL AND u.status = 'active'
        """, list({r["entity_id"] for r in rows}))

        for r in rows:
            await _log_audit(
                conn, None, "SEAL_ESCALATED", "field_inspection", str(r["id"]),
                {"hours": hours, "entity": r["entity_code"],
                 "company": r["company_name"]},
            )

        try:
            from html import escape
            from app.modules.inspections.services.field_sla_service import FieldSLAService
            sla = FieldSLAService()
            for email in {x["email"] for x in recipients}:
                mine = [
                    r for r in rows
                    if any(x["email"] == email and x["entity_id"] in (None, r["entity_id"])
                           for x in recipients)
                ]
                if not mine:
                    continue
                rows_html = "".join(
                    f"<tr><td>{escape(str(r['company_name'] or '-'))}</td>"
                    f"<td>{escape(str(r['entity_code']))} — {escape(str(r['location_name'] or '-'))}</td>"
                    f"<td>{escape(str(r['seal_reason'] or '-'))}</td>"
                    f"<td>{escape(str(r['agent_name'] or '-'))}</td>"
                    f"<td>{r['seal_proposed_at']:%d/%m/%Y %H:%M}</td></tr>"
                    for r in mine
                )
                html_body = sla._build_table_email(
                    title="Precintos pendientes de decisión",
                    subtitle=(
                        f"{len(mine)} propuesta(s) de precinto sin respuesta desde "
                        f"hace más de {hours} h. Un precinto nunca se aprueba "
                        f"automáticamente: se requiere su decisión."
                    ),
                    color="#b45309",
                    headers=["Empresa", "Entidad — sede", "Motivo", "Agente", "Propuesto"],
                    rows_html=rows_html,
                    action_text="Aprobar o rechazar en el panel de supervisión de inspecciones.",
                )
                await sla._send_email_async(
                    email, f"[ESCALADO] {len(mine)} precinto(s) sin decisión", html_body,
                )
        except Exception as e:
            logger.warning(f"Seal escalation e-mail failed: {e}")

        logger.info(f"Escalated {len(rows)} unanswered seal proposal(s)")
        return len(rows)

    # ============================================================
    # FORMAL NOTICE SETTLEMENT (called on every completed payment)
    # ============================================================

    @staticmethod
    async def settle_formal_notices(conn, license_ids: List[UUID], payment_id) -> int:
        """Formal notices (MED) whose targeted obligations are now all paid
        are SETTLED: an open notice closes (completed, result recomputed),
        a pending seal for non-payment is withdrawn (seal_rejected). A
        settled notice never supports a seal for non-payment again.
        Same rule as the backfill of migration 349.
        """
        if not license_ids:
            return 0
        rows = await conn.fetch("""
            WITH cand AS (
                SELECT fi.id, fi.status, fi.seal_reason, fi.activity_conforme
                FROM field_inspections fi
                WHERE fi.license_id = ANY($1::uuid[])
                  AND fi.mise_en_demeure_issued
                  AND fi.med_settled_at IS NULL
                  AND jsonb_typeof(fi.mise_en_demeure_obligations) = 'array'
                  AND jsonb_array_length(fi.mise_en_demeure_obligations) > 0
                  AND NOT EXISTS (
                      SELECT 1 FROM license_obligations lo
                      WHERE lo.id IN (
                          SELECT e::uuid FROM jsonb_array_elements_text(
                              fi.mise_en_demeure_obligations) e)
                        AND lo.status <> ALL($3::text[])
                  )
                FOR UPDATE OF fi
            )
            UPDATE field_inspections fi
            SET med_settled_at = NOW(),
                med_settled_payment_id = $2,
                status = CASE
                    WHEN cand.status = 'mise_en_demeure' THEN 'completed'
                    WHEN cand.status = 'seal_proposed'
                         AND cand.seal_reason = 'non_paiement_apres_med' THEN 'seal_rejected'
                    ELSE fi.status END,
                result = CASE
                    WHEN cand.status = 'mise_en_demeure' THEN
                        CASE WHEN cand.activity_conforme IS FALSE
                             THEN 'non_conforme' ELSE 'conforme' END
                    ELSE fi.result END,
                seal_applied = CASE
                    WHEN cand.status = 'seal_proposed'
                         AND cand.seal_reason = 'non_paiement_apres_med' THEN false
                    ELSE fi.seal_applied END,
                seal_rejection_reason = CASE
                    WHEN cand.status = 'seal_proposed'
                         AND cand.seal_reason = 'non_paiement_apres_med'
                    THEN 'Requerimiento saldado por el pago de la empresa'
                    ELSE fi.seal_rejection_reason END,
                updated_at = NOW()
            FROM cand
            WHERE fi.id = cand.id
            RETURNING fi.id, cand.status AS previous_status, fi.status
        """, list(license_ids), UUID(str(payment_id)) if payment_id else None,
            list(PAID_OBLIGATION_STATES))
        for r in rows:
            await _log_audit(
                conn, None, "MED_SETTLED", "field_inspection", str(r["id"]),
                {"payment_id": str(payment_id), "from": r["previous_status"],
                 "to": r["status"]},
            )
        if rows:
            logger.info(f"Settled {len(rows)} formal notice(s) after payment {payment_id}")
        return len(rows)

    # ============================================================
    # VERIFY LICENSE (Agent Mode)
    # ============================================================

    @staticmethod
    async def verify_license_for_agent(
        conn, user_id: UUID,
        license_id: Optional[UUID] = None,
        nif: Optional[str] = None,
    ) -> Dict:
        """Get enriched license data for agent field verification.

        Plan P3 — INSPECTION_BUNDLE_P3_DETAIL.md §3 P3.E:
          Returns all obligations of the licence (unfiltered) plus computed
          fields that let the mobile UI show which ones the agent may collect:

            - existing_dossier: {service_request_id, reference, source, status,
                                 created_at} | None (if SR already linked)
            - has_pending_citizen_payment: bool
            - pending_payment_info: {payment_reference, ...} | None
            - obligations[*].agent_restricted: bool per obligation
            - restricted_obligations: [UUID] list of blocked ones
            - agent_can_collect_all: bool
            - agent_scope: {allowed_fee_types, required_ministry_id,
                            is_polyvalent, is_independent, role_code}
        """
        ctx = await InspectionService.resolve_inspector_context(conn, user_id)

        if not license_id and nif:
            # Search by NIF (GE-format) or registration_number (PE-format)
            found = await InspectionRepository.find_license_by_identifier(
                conn, nif
            )
            if not found:
                raise ValueError(
                    f"No current license found for identifier: {nif}. "
                    f"Search covers both NIF (GExxxxx) and N° Registro (PE-xxxxxx)."
                )
            license_id = found["license_id"]

        if not license_id:
            raise ValueError("Either license_id or nif/registration_number is required")

        # Fetch unfiltered licence + obligations. Agent scope filtering is
        # done post-query so we can return restricted_obligations metadata.
        result = await InspectionRepository.get_license_for_verification(
            conn, license_id, ctx["entity_id"],
            fee_type=None,  # No filter — caller computes restricted_obligations
        )

        if not result:
            raise ValueError(f"License {license_id} not found")

        # Resolve OMS agent scope (Plan P3 — D2/D3)
        # Wrap in try/except so non-OMS users (ex: legacy staff) still get
        # license data for read-only consultation (no collection rights).
        from app.modules.fiscal_services.services.oms_agent_service import (
            OmsAgentService,
        )
        try:
            oms_ctx = await OmsAgentService.resolve_agent_context(conn, user_id)
            allowed_fee_types, required_ministry_id = (
                OmsAgentService.compute_collection_scope(oms_ctx)
            )
            agent_scope = {
                "role_code": oms_ctx.get("role_code"),
                "allowed_fee_types": (
                    sorted(allowed_fee_types) if allowed_fee_types else None
                ),
                "required_ministry_id": required_ministry_id,
                "is_polyvalent": bool(oms_ctx.get("is_polyvalent")),
                "is_independent": bool(oms_ctx.get("is_independent")),
                "is_supervisor": bool(oms_ctx.get("is_supervisor")),
            }
        except ValueError:
            oms_ctx = None
            allowed_fee_types = set()
            required_ministry_id = None
            agent_scope = {
                "role_code": None,
                "allowed_fee_types": [],
                "required_ministry_id": None,
                "is_polyvalent": False,
                "is_independent": False,
                "is_supervisor": False,
            }

        # Mark each obligation with agent_restricted flag
        obligations = result.get("obligations", [])
        restricted_ids: List[str] = []
        for o in obligations:
            obl_fee_type = o.get("fee_type")
            obl_ministry_id = o.get("ministry_id")
            is_restricted = False
            reason = None

            if oms_ctx is None:
                is_restricted = True
                reason = "non_oms_user"
            elif allowed_fee_types is not None and obl_fee_type not in allowed_fee_types:
                is_restricted = True
                reason = f"fee_type_{obl_fee_type}_not_in_scope"
            elif required_ministry_id is not None and obl_ministry_id != required_ministry_id:
                is_restricted = True
                reason = f"ministry_{obl_ministry_id}_not_agent_ministry"

            o["agent_restricted"] = is_restricted
            o["agent_restricted_reason"] = reason
            if is_restricted:
                restricted_ids.append(str(o["id"]))

        result["restricted_obligations"] = restricted_ids
        result["agent_can_collect_all"] = len(restricted_ids) == 0
        result["agent_scope"] = agent_scope

        # Existing dossier (lazy-created SR linked to the licence) — Plan P3 D4
        dossier_row = await conn.fetchrow(
            """
            SELECT sr.id, sr.reference, sr.source, sr.status::text AS status,
                   sr.created_at
            FROM commercial_licenses cl
            JOIN service_requests sr ON sr.id = cl.service_request_id
            WHERE cl.id = $1
              AND cl.service_request_id IS NOT NULL
            """,
            license_id,
        )
        if dossier_row:
            result["existing_dossier"] = {
                "service_request_id": str(dossier_row["id"]),
                "reference": dossier_row["reference"],
                "source": dossier_row["source"],
                "status": dossier_row["status"],
                "created_at": dossier_row["created_at"].isoformat()
                              if dossier_row["created_at"] else None,
            }
        else:
            result["existing_dossier"] = None

        # Pending citizen payment (Plan P3 D5) — signals active online payment
        pending_row = await conn.fetchrow(
            """
            SELECT sp.payment_reference, sp.payment_method,
                   sp.total_amount, sp.workflow_status::text AS workflow_status,
                   sp.created_at
            FROM commercial_licenses cl
            JOIN service_requests sr ON sr.id = cl.service_request_id
            JOIN service_payments sp ON sp.service_request_id = sr.id
            WHERE cl.id = $1
              AND sp.workflow_status NOT IN (
                  'completed', 'rejected_by_agent', 'expired',
                  'cancelled_by_user', 'cancelled_by_agent'
              )
            ORDER BY sp.created_at DESC
            LIMIT 1
            """,
            license_id,
        )
        if pending_row:
            result["has_pending_citizen_payment"] = True
            result["pending_payment_info"] = {
                "payment_reference": pending_row["payment_reference"],
                "payment_method": pending_row["payment_method"],
                "total_amount": float(pending_row["total_amount"])
                                if pending_row["total_amount"] is not None else None,
                "workflow_status": pending_row["workflow_status"],
                "created_at": pending_row["created_at"].isoformat()
                              if pending_row["created_at"] else None,
            }
        else:
            result["has_pending_citizen_payment"] = False
            result["pending_payment_info"] = None

        return result

    # ============================================================
    # LIVE STATUS (Phase 8 — Real-Time View)
    # ============================================================

    @staticmethod
    async def get_live_agent_status(conn, entity_id: UUID, entity_location_id: UUID = None) -> dict:
        """Get real-time agent status for a supervisor's entity.

        Single CTE query fetching:
        - Agent profiles with last_activity_at
        - Today's inspection stats per agent
        - Current in-progress inspections
        - Cash collection totals
        - Entity-wide counters

        Cached in Redis for 30s to prevent DB hammering from polling.
        """
        from app.core.cache import get_cache

        cache = get_cache()
        loc_suffix = f":loc:{entity_location_id}" if entity_location_id else ""
        cache_key = f"live_status:entity:{entity_id}{loc_suffix}"

        cached = await cache.get(cache_key)
        if cached:
            return cached

        # Fetch configurable thresholds from system_rules
        thresholds = await conn.fetch("""
            SELECT rule_code, rule_value
            FROM system_rules
            WHERE rule_code IN ('AGENT_STATUS_IDLE_MINUTES', 'AGENT_STATUS_OFFLINE_MINUTES')
              AND is_active = true
        """)
        idle_minutes = 120
        offline_minutes = 240
        for t in thresholds:
            val = t["rule_value"]
            # rule_value is JSONB — safely parse as int
            try:
                minutes = int(val) if isinstance(val, (int, float)) else int(str(val).strip('"'))
            except (ValueError, TypeError):
                continue  # Skip invalid values, keep defaults
            if t["rule_code"] == "AGENT_STATUS_IDLE_MINUTES":
                idle_minutes = minutes
            elif t["rule_code"] == "AGENT_STATUS_OFFLINE_MINUTES":
                offline_minutes = minutes

        # Build location filter for secondary-site supervisors
        location_filter = ""
        query_params = [entity_id]
        if entity_location_id:
            location_filter = "AND ap.entity_location_id = $2"
            query_params.append(entity_location_id)

        # Single CTE query — O(agents) not O(inspections)
        rows = await conn.fetch(f"""
            WITH agent_base AS (
                SELECT
                    ap.id AS agent_profile_id,
                    ap.user_id AS agent_id,
                    u.full_name AS agent_name,
                    ap.last_activity_at,
                    EXTRACT(EPOCH FROM (NOW() - ap.last_activity_at)) / 60.0
                        AS minutes_since_activity
                FROM agent_profiles ap
                JOIN users u ON u.id = ap.user_id
                WHERE ap.entity_id = $1
                  AND ap.is_active = true
                  {location_filter}
            ),
            today_stats AS (
                SELECT
                    fi.agent_id,
                    COUNT(*) AS inspections_today,
                    COALESCE(SUM(fi.payment_amount) FILTER (WHERE fi.payment_collected), 0)
                        AS cash_collected_today
                FROM field_inspections fi
                WHERE fi.entity_id = $1
                  AND fi.inspection_date = CURRENT_DATE
                GROUP BY fi.agent_id
            ),
            in_progress AS (
                SELECT
                    fi.agent_id,
                    fi.id AS inspection_id,
                    fi.gps_latitude,
                    fi.gps_longitude,
                    ROW_NUMBER() OVER (PARTITION BY fi.agent_id ORDER BY fi.updated_at DESC)
                        AS rn
                FROM field_inspections fi
                WHERE fi.entity_id = $1
                  AND fi.status = 'in_progress'
            )
            SELECT
                ab.agent_profile_id,
                ab.agent_id,
                ab.agent_name,
                ab.last_activity_at,
                ab.minutes_since_activity,
                COALESCE(ts.inspections_today, 0) AS inspections_today,
                COALESCE(ts.cash_collected_today, 0) AS cash_collected_today,
                ip.inspection_id AS current_inspection_id,
                ip.gps_latitude AS last_gps_latitude,
                ip.gps_longitude AS last_gps_longitude
            FROM agent_base ab
            LEFT JOIN today_stats ts ON ts.agent_id = ab.agent_id
            LEFT JOIN in_progress ip ON ip.agent_id = ab.agent_id AND ip.rn = 1
            ORDER BY ab.minutes_since_activity ASC NULLS LAST
        """, *query_params)

        # Build agent statuses
        agents = []
        counters = {
            "active_agents": 0,
            "idle_agents": 0,
            "offline_agents": 0,
            "total_agents": 0,
            "inspections_today": 0,
            "inspections_in_progress": 0,
            "cash_collected_today": 0,
            "cash_pending_reconciliation": 0,
        }

        for r in rows:
            mins = r["minutes_since_activity"]
            if mins is not None and mins < idle_minutes:
                status = "active"
            elif mins is not None and mins < offline_minutes:
                status = "idle"
            else:
                status = "offline"

            agent = {
                "agent_id": str(r["agent_id"]),
                "agent_profile_id": str(r["agent_profile_id"]),
                "agent_name": r["agent_name"],
                "status": status,
                "last_activity_at": r["last_activity_at"].isoformat() if r["last_activity_at"] else None,
                "minutes_since_activity": int(mins) if mins is not None else None,
                "inspections_today": r["inspections_today"],
                "cash_collected_today": float(r["cash_collected_today"]),
                "current_inspection_id": str(r["current_inspection_id"]) if r["current_inspection_id"] else None,
                "last_gps_latitude": float(r["last_gps_latitude"]) if r["last_gps_latitude"] is not None else None,
                "last_gps_longitude": float(r["last_gps_longitude"]) if r["last_gps_longitude"] is not None else None,
            }
            agents.append(agent)

            counters["total_agents"] += 1
            if status == "active":
                counters["active_agents"] += 1
            elif status == "idle":
                counters["idle_agents"] += 1
            else:
                counters["offline_agents"] += 1
            counters["inspections_today"] += r["inspections_today"]
            counters["cash_collected_today"] += float(r["cash_collected_today"])
            if r["current_inspection_id"]:
                counters["inspections_in_progress"] += 1

        # Get pending reconciliation amount
        pending = await conn.fetchrow("""
            SELECT COALESCE(SUM(total_amount), 0) AS pending
            FROM service_payments
            WHERE collection_type = 'field'
              AND workflow_status = 'field_collected'
              AND entity_code = (SELECT code FROM entities WHERE id = $1)
        """, entity_id)
        counters["cash_pending_reconciliation"] = float(pending["pending"]) if pending else 0

        from datetime import datetime, timezone
        result = {
            "agents": agents,
            "counters": counters,
            "cached_at": datetime.now(timezone.utc).isoformat(),
        }

        # Cache for 30s
        await cache.set(cache_key, result, ttl=30)

        return result
