"""Post-commit effects of a review decision.

Shared by the agent decision (POST /agent/service-requests/{id}/decision) and
the supervisor approve/reject on escalations, so both book the appointment,
generate the validation certificate, notify the citizen and complete the
batch in the same way. Background tasks open their own pooled connection.
"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Dict, List, Optional
from uuid import UUID
import json
import logging

import asyncpg
from fastapi import BackgroundTasks

from app.core.events import EventBus, EventType
from app.database.connection import get_db_pool
from app.modules.batch_requests.repositories.batch_repository import batch_repository
from . import request_transitions as transitions
from .appointment_scheduler import appointment_scheduler
from .summary_pdf_service import SummaryPDFService
from .workflow_engine import workflow_engine

logger = logging.getLogger(__name__)


async def _publish_batch_completed_event(db: asyncpg.Connection, batch_id: UUID) -> None:
    """Publish BATCH_COMPLETED event with batch details for notification."""
    try:
        batch = await db.fetchrow("""
            SELECT br.reference, br.workflow_code, br.total_items,
                   br.total_amount, br.currency, br.submitted_by,
                   u.email, u.full_name
            FROM batch_requests br
            LEFT JOIN users u ON u.id = br.submitted_by
            WHERE br.id = $1
        """, batch_id)
        if batch:
            EventBus.publish_nowait(EventType.BATCH_COMPLETED, {
                "batch_id": str(batch_id),
                "batch_reference": batch["reference"],
                "user_id": str(batch["submitted_by"]),
                "user_email": batch["email"],
                "user_name": batch["full_name"] or "",
                "workflow_code": batch["workflow_code"],
                "total_items": batch["total_items"],
                "amount": float(batch["total_amount"] or 0),
                "currency": batch["currency"] or "XAF",
                "preferred_language": "es",
            })
    except Exception as e:
        logger.error(f"Failed to publish BATCH_COMPLETED for {batch_id}: {e}")



@dataclass
class DecisionEffects:
    """Post-commit effects of a decision, shared by the agent decision and the
    supervisor approve/reject (same appointment booking, certificate PDF,
    citizen notification and batch completion for both)."""

    request_id: UUID
    request_ref: str
    workflow_code: str
    user_id: UUID
    form_data_raw: Any
    batch_id: Optional[UUID]
    existing_cita: Any
    new_status: str
    actor_name: str
    actor_id: str
    # Filled by after_approve() from the workflow row (defaults = no appointment).
    workflow_name: Optional[str] = None
    requires_appointment: bool = False

    @classmethod
    def from_result(cls, result: "transitions.DecisionResult", *, actor) -> "DecisionEffects":
        sr = result.request
        return cls(
            request_id=sr.id,
            request_ref=sr.reference or "",
            workflow_code=sr.workflow_code or "",
            user_id=sr.user_id,
            form_data_raw=sr.form_data or {},
            batch_id=sr.batch_id,
            existing_cita=sr.cita_date,
            new_status=result.new_status,
            actor_name=f"{getattr(actor, 'first_name', '') or ''} {getattr(actor, 'last_name', '') or ''}".strip(),
            actor_id=str(actor.id),
        )

    async def after_approve(self, db) -> "tuple[str, Optional[Dict]]":
        """Appointment info for the PDF; auto-reserve one when the workflow needs
        it and none is booked (then DOSSIER_VALIDE -> COMPLETED)."""
        workflow = await db.fetchrow(
            "SELECT requires_appointment, name_es FROM workflows WHERE code = $1", self.workflow_code
        )
        self.workflow_name = (workflow.get('name_es') if workflow else None) or self.workflow_code
        self.requires_appointment = bool(workflow and workflow.get('requires_appointment'))
        appointment_info = None
        if self.existing_cita:
            cita_row = await db.fetchrow(
                "SELECT cita_date, cita_time, cita_location FROM service_requests WHERE id = $1",
                self.request_id
            )
            if cita_row and cita_row['cita_date']:
                appointment_info = {
                    "date": cita_row['cita_date'].isoformat(),
                    "time": cita_row['cita_time'].isoformat() if cita_row.get('cita_time') else "",
                    "location": cita_row.get('cita_location') or ""
                }
        elif self.requires_appointment:
            try:
                reservation = await appointment_scheduler.reserve_appointment(
                    db=db, service_request_id=self.request_id,
                    workflow_code=self.workflow_code, validation_date=date.today()
                )
                appointment_info = {
                    "date": reservation.appointment_date.isoformat(),
                    "time": reservation.appointment_time.isoformat(),
                    "location": reservation.appointment_location
                }
                # Booking the appointment completes the file only if nothing
                # is left to pay; an unpaid approved file stays DOSSIER_VALIDE.
                if self.new_status == "DOSSIER_VALIDE" and await transitions.is_settled(db, self.request_id):
                    async with db.transaction():
                        advanced = await db.fetchval("""
                            UPDATE service_requests
                            SET status = 'COMPLETED', completed_at = COALESCE(completed_at, NOW()),
                                updated_at = NOW()
                            WHERE id = $1 AND status::text = 'DOSSIER_VALIDE'
                            RETURNING id
                        """, self.request_id)
                        if advanced:
                            await db.execute("""
                                INSERT INTO service_request_history
                                (service_request_id, action, previous_status, new_status, performed_by, comment)
                                VALUES ($1, 'status_change', 'DOSSIER_VALIDE', 'COMPLETED', $2,
                                        'Auto-advance: appointment auto-reserved, process complete')
                            """, self.request_id, UUID(self.actor_id))
                    if advanced:
                        self.new_status = "COMPLETED"
                        logger.info(f"Auto-advanced {self.request_ref} to COMPLETED after cita auto-reservation")
            except Exception as e:
                logger.warning(f"Post-approval appointment scheduling failed for {self.request_id}: {e}")
        return self.new_status, appointment_info

    def schedule_approve(self, background_tasks: BackgroundTasks, appointment_info: Optional[Dict]) -> None:
        background_tasks.add_task(
            _bg_approve_pdf_and_notify,
            request_id=self.request_id,
            request_ref=self.request_ref,
            workflow_code=self.workflow_code,
            workflow_name=self.workflow_name or self.workflow_code,
            user_id=self.user_id,
            form_data_raw=self.form_data_raw,
            appointment_info=appointment_info,
            agent_name=self.actor_name,
            agent_id_str=self.actor_id,
            batch_id=self.batch_id,
            requires_appointment=self.requires_appointment,
        )

    def schedule_reject(self, background_tasks: BackgroundTasks, rejection_reason: str) -> None:
        background_tasks.add_task(
            _bg_reject_notify,
            request_id=self.request_id,
            request_ref=self.request_ref,
            workflow_code=self.workflow_code,
            user_id=self.user_id,
            agent_id_str=self.actor_id,
            rejection_reason=rejection_reason,
            batch_id=self.batch_id,
        )

    def schedule_request_documents(self, background_tasks: BackgroundTasks,
                                   history_comment: Optional[str],
                                   requested_documents: Optional[List[str]]) -> None:
        background_tasks.add_task(
            _bg_request_docs_notify,
            request_id=self.request_id,
            request_ref=self.request_ref,
            workflow_code=self.workflow_code,
            user_id=self.user_id,
            agent_id_str=self.actor_id,
            history_comment=history_comment,
            requested_documents=requested_documents,
        )


# ═══════════════════════════════════════════════════════════════
# BACKGROUND TASKS for make_decision (PDF + notifications)
# Runs AFTER HTTP response, using its own DB connection from pool.
# ═══════════════════════════════════════════════════════════════

async def _bg_approve_pdf_and_notify(
    *,
    request_id: UUID,
    request_ref: str,
    workflow_code: str,
    workflow_name: str,
    user_id: UUID,
    form_data_raw: Any,
    appointment_info: Optional[Dict],
    agent_name: str,
    agent_id_str: str,
    batch_id: Optional[UUID],
    requires_appointment: bool = False,
):
    """Background: generate validation PDF, send notification, check batch."""
    pool = await get_db_pool()
    async with pool.acquire() as db:
        try:
            # ── Parallel fetch: user + documents + payment + agent entity ──
            form_data = form_data_raw if isinstance(form_data_raw, dict) else {}
            if isinstance(form_data_raw, str):
                try:
                    form_data = json.loads(form_data_raw)
                except (json.JSONDecodeError, TypeError):
                    form_data = {}

            # Sequential queries — asyncpg forbids concurrent ops on a single connection
            user_info = await db.fetchrow(
                "SELECT id, email, first_name, last_name, phone_number, preferred_language FROM users WHERE id = $1",
                user_id
            )
            docs_rows = await db.fetch("""
                SELECT COALESCE(dt.document_name_es, srd.document_name, srd.document_code) as doc_name,
                       srd.is_valid
                FROM service_request_documents srd
                LEFT JOIN document_templates dt ON dt.template_code = srd.document_code
                WHERE srd.service_request_id = $1
            """, request_id)
            tariff_row = await db.fetchrow("""
                SELECT total_amount, workflow_status, payment_method
                FROM service_payments
                WHERE service_request_id = $1
                ORDER BY created_at DESC LIMIT 1
            """, request_id)
            agent_entity_row = await db.fetchrow("""
                SELECT el.location_name FROM entity_locations el
                JOIN agent_profiles ap ON ap.entity_location_id = el.id
                WHERE ap.user_id = $1 AND ap.is_active = true
                LIMIT 1
            """, UUID(agent_id_str))

            if not user_info:
                logger.warning(f"[bg_approve] User {user_id} not found for SR {request_id}")
                return

            language = user_info['preferred_language'] or 'es'
            agent_entity = agent_entity_row['location_name'] if agent_entity_row else 'DGI'

            # ── Build dynamic data sections from workflow ──
            data_sections = []
            photo_url = None
            solicitud_type = form_data.get('tipo_solicitud', 'expedicion')
            try:
                workflow_obj = workflow_engine.get_workflow_by_string(workflow_code)
                if workflow_obj and hasattr(workflow_obj, 'get_pdf_data_sections'):
                    from ..workflows.workflow_interface import WorkflowContext, WorkflowCode as WfCode
                    from ..models.enums import SolicitudType as SolType
                    # Resolve solicitud_type from form_data or default
                    sol_type_str = form_data.get('solicitud_type', 'expedicion')
                    try:
                        sol_type = SolType(sol_type_str)
                    except ValueError:
                        sol_type = SolType.EXPEDICION
                    ctx = WorkflowContext(
                        service_request_id=request_id,
                        user_id=user_id,
                        workflow_code=WfCode(workflow_code),
                        solicitud_type=sol_type,
                        form_data=form_data,
                    )
                    data_sections = workflow_obj.get_pdf_data_sections(ctx)
            except Exception as e:
                logger.warning(f"[bg_approve] Failed to build data_sections for {request_id}: {e}")

            # ── Fetch citizen photo from uploaded documents (photo_carnet) ──
            photo_url = None
            try:
                photo_codes = ("photo_carnet", "fotografias", "foto_carnet")
                photo_doc = await db.fetchrow("""
                    SELECT file_path FROM service_request_documents
                    WHERE service_request_id = $1 AND document_code = ANY($2::text[])
                    AND file_path IS NOT NULL
                    LIMIT 1
                """, request_id, list(photo_codes))
                if photo_doc and photo_doc['file_path']:
                    # The module path and keyword were wrong (ImportError
                    # swallowed below): the photo never reached the PDF.
                    # Short-lived URL: it is fetched immediately by the
                    # PDF renderer.
                    from app.modules.documents.services.storage_service import (
                        firebase_storage_service,
                    )
                    photo_url = await firebase_storage_service.get_signed_url(
                        photo_doc['file_path'], expiration_hours=10 / 60
                    )
            except Exception as e:
                logger.warning(f"[bg_approve] Failed to fetch photo for {request_id}: {e}")

            # ── Prepare documents list ──
            documents = []
            for doc in docs_rows:
                is_verified = doc.get('is_valid', False) is True
                documents.append({
                    "name": doc['doc_name'] or 'Document',
                    "validation_status": "verified" if is_verified else "pending",
                })

            # ── Prepare tariff ──
            tariff = {
                "base_amount": float(tariff_row['total_amount']) if tariff_row and tariff_row['total_amount'] else 0,
                "additional_fees": [],
                "total_amount": float(tariff_row['total_amount']) if tariff_row and tariff_row['total_amount'] else 0,
            }
            payment_status = tariff_row['workflow_status'] if tariff_row else None

            # ── Appointment for PDF ──
            appointment_pdf = None
            if appointment_info:
                appointment_pdf = {
                    "date": appointment_info['date'],
                    "time": appointment_info['time'],
                    "location": appointment_info.get('location') or '',
                }

            # ── Generate validation certificate PDF (v2: dynamic sections + official design) ──
            pdf_attachment = None
            try:
                pdf_service = SummaryPDFService()
                pdf_bytes = await pdf_service.generate_validation_certificate_v2(
                    request_number=request_ref,
                    workflow_name=workflow_name,
                    solicitud_type=solicitud_type,
                    data_sections=data_sections,
                    documents=documents,
                    tariff=tariff,
                    appointment=appointment_pdf,
                    agent_name=agent_name,
                    agent_entity=agent_entity,
                    photo_url=photo_url,
                    payment_status=payment_status,
                    language=language,
                )
                pdf_filename = f"certificat_validation_{request_ref}.pdf"
                pdf_attachment = [(pdf_filename, pdf_bytes, "application/pdf")]
                logger.info(f"[bg_approve] Generated PDF: {pdf_filename} ({len(pdf_bytes)} bytes)")
            except Exception as e:
                logger.warning(f"[bg_approve] PDF generation failed for {request_id}: {e}")

            # ── Build next_steps message for citizen notification ──
            sr_state = await db.fetchrow(
                "SELECT status::text, cita_date, cita_time, cita_location FROM service_requests WHERE id = $1",
                request_id
            )
            current_sr_status = sr_state['status'] if sr_state else "COMPLETED"

            next_steps_es = ""
            next_steps_fr = ""
            if current_sr_status == "COMPLETED" and sr_state and sr_state.get('cita_date'):
                # Completed with appointment — tell citizen when/where to go
                cita_str = sr_state['cita_date'].strftime("%d/%m/%Y")
                hora_str = sr_state['cita_time'].strftime("%H:%M") if sr_state.get('cita_time') else ""
                loc = sr_state.get('cita_location') or (appointment_info.get('location', '') if appointment_info else '')
                next_steps_es = (
                    f"<strong>Proximos pasos:</strong> Presentese el {cita_str}"
                    f"{' a las ' + hora_str if hora_str else ''}"
                    f"{' en ' + loc if loc else ''} con los documentos originales."
                )
                next_steps_fr = (
                    f"<strong>Prochaines etapes:</strong> Presentez-vous le {cita_str}"
                    f"{' a ' + hora_str if hora_str else ''}"
                    f"{' a ' + loc if loc else ''} avec les documents originaux."
                )
            elif current_sr_status == "COMPLETED":
                # Completed without appointment — no further action needed
                next_steps_es = "<strong>Proximos pasos:</strong> Su tramite ha sido completado exitosamente."
                next_steps_fr = "<strong>Prochaines etapes:</strong> Votre demarche a ete completee avec succes."
            elif current_sr_status == "DOSSIER_VALIDE":
                # Edge case: waiting for citizen to book cita
                next_steps_es = "<strong>Proximos pasos:</strong> Su dossier esta validado. Por favor programe su cita."
                next_steps_fr = "<strong>Prochaines etapes:</strong> Votre dossier est valide. Veuillez programmer votre rendez-vous."

            next_steps = next_steps_fr if language == 'fr' else next_steps_es

            # ── Publish event ──
            event_payload = {
                "request_id": str(request_id),
                "reference": request_ref,
                "user_id": str(user_info['id']),
                "user_email": user_info['email'],
                "user_name": f"{user_info['first_name']} {user_info['last_name']}",
                "user_phone": user_info['phone_number'],
                "preferred_language": language,
                "workflow_code": workflow_code,
                "workflow_name": workflow_name,
                "agent_id": agent_id_str,
                "next_steps": next_steps,
                "appointment_date": appointment_info['date'] if appointment_info else None,
                "appointment_time": appointment_info['time'] if appointment_info else None,
                "location": appointment_info.get('location') if appointment_info else None,
                "timestamp": datetime.now().isoformat(),
            }
            if pdf_attachment:
                event_payload["attachments"] = pdf_attachment
            EventBus.publish_nowait(EventType.REQUEST_APPROVED, event_payload)

            # ── Batch auto-completion ──
            if batch_id:
                try:
                    completed = await batch_repository.check_and_complete_batch(db, batch_id)
                    if completed:
                        logger.info(f"[bg_approve] Batch auto-completed after approval of SR {request_id}")
                        await _publish_batch_completed_event(db, batch_id)
                except Exception as e:
                    logger.error(f"[bg_approve] Batch check failed for SR {request_id}: {e}")

        except Exception as e:
            logger.error(f"[bg_approve] Background task failed for SR {request_id}: {e}", exc_info=True)


async def _bg_reject_notify(
    *,
    request_id: UUID,
    request_ref: str,
    workflow_code: str,
    user_id: UUID,
    agent_id_str: str,
    rejection_reason: str,
    batch_id: Optional[UUID],
):
    """Background: send rejection notification, check batch."""
    pool = await get_db_pool()
    async with pool.acquire() as db:
        try:
            user_info = await db.fetchrow(
                "SELECT id, email, first_name, last_name, phone_number, preferred_language FROM users WHERE id = $1",
                user_id
            )
            if user_info:
                EventBus.publish_nowait(
                    EventType.REQUEST_REJECTED,
                    {
                        "request_id": str(request_id),
                        "reference": request_ref,
                        "user_id": str(user_info['id']),
                        "user_email": user_info['email'],
                        "user_name": f"{user_info['first_name']} {user_info['last_name']}",
                        "user_phone": user_info['phone_number'],
                        "preferred_language": user_info['preferred_language'] or 'es',
                        "workflow_code": workflow_code,
                        "agent_id": agent_id_str,
                        "reason": rejection_reason,
                        "rejection_reason": rejection_reason,
                        "timestamp": datetime.now().isoformat(),
                    }
                )
            if batch_id:
                completed = await batch_repository.check_and_complete_batch(db, batch_id)
                if completed:
                    logger.info(f"[bg_reject] Batch auto-completed after rejection of SR {request_id}")
                    await _publish_batch_completed_event(db, batch_id)
        except Exception as e:
            logger.error(f"[bg_reject] Background task failed for SR {request_id}: {e}", exc_info=True)


async def _bg_request_docs_notify(
    *,
    request_id: UUID,
    request_ref: str,
    workflow_code: str,
    user_id: UUID,
    agent_id_str: str,
    history_comment: Optional[str],
    requested_documents: Optional[list],
):
    """Background: send document request notification."""
    pool = await get_db_pool()
    async with pool.acquire() as db:
        try:
            user_info = await db.fetchrow(
                "SELECT id, email, first_name, last_name, phone_number, preferred_language FROM users WHERE id = $1",
                user_id
            )
            if user_info:
                event_payload = {
                    "request_id": str(request_id),
                    "reference": request_ref,
                    "user_id": str(user_info['id']),
                    "user_email": user_info['email'],
                    "user_name": f"{user_info['first_name']} {user_info['last_name']}",
                    "user_phone": user_info['phone_number'],
                    "preferred_language": user_info['preferred_language'] or 'es',
                    "workflow_code": workflow_code,
                    "agent_id": agent_id_str,
                    "comments": history_comment,
                    "timestamp": datetime.now().isoformat(),
                }
                if requested_documents:
                    event_payload["requested_documents"] = requested_documents
                EventBus.publish_nowait(EventType.REQUEST_DOCUMENTS_REQUIRED, event_payload)
        except Exception as e:
            logger.error(f"[bg_request_docs] Background task failed for SR {request_id}: {e}", exc_info=True)


# ═══════════════════════════════════════════════════════════════
# ESCALATION
# ═══════════════════════════════════════════════════════════════
