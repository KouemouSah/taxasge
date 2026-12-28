"""Single entry point for the review-stage lifecycle of a service request.

A request under review lives in three stores that must move together:

* ``service_requests``  ``assigned_to`` (users.id), ``escalated*``, ``status``
* ``agent_work_queue``  who may decide (``assigned_to`` users.id + ``status``)
* ``assignments``       workload and auto-assignment (``agent_profile_id``);
  ``agent_workloads.current_assignments`` is recomputed by the trigger
  ``trg_assignments_refresh_workload`` from the rows in assigned/in_progress.

Every transition below runs in ONE transaction that first locks the
``service_requests`` row (``FOR UPDATE``), checks the state under that lock,
then writes the three stores, the history and, when the request must find a
new agent, the assignment outbox. Routes never write these stores directly.

Canonical states (item_type = 'service_request'):

==============  ===================  ======================  ==================
state           service_requests     agent_work_queue        assignments
==============  ===================  ======================  ==================
unassigned      assigned_to NULL     pending, no assignee    none open
assigned        assigned_to = U      assigned, U             one 'assigned' (P)
waiting docs    DOCUMENTS_REQUIRED   waiting_documents, U    one 'assigned' (P)
escalated       escalated, no agent  escalated, no assignee  none open
docs, released  DOCUMENTS_REQUIRED   waiting_documents, none none open (dispatched on re-submission)
decided         terminal status      completed / cancelled   'completed' / 'cancelled'
==============  ===================  ======================  ==================

A file waiting for the citizen keeps its 'assigned' assignment: the agent
still owns it and gets it back on re-submission. ``pending_review`` is NOT
used for it: that status means "awaiting review" to the stalled-assignment
alerts (escalation_sla_service), which would fire on every waiting file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence
from uuid import UUID

import asyncpg
from loguru import logger

from app.modules.staff_notifications import service as staff_notifications

ITEM_TYPE = "service_request"
REVIEW_STATUSES: tuple = ("SUBMITTED", "UNDER_REVIEW")
REASSIGNABLE_STATUSES: tuple = REVIEW_STATUSES + ("DOCUMENTS_REQUIRED",)
OPEN_ASSIGNMENT_STATUSES: tuple = ("assigned", "in_progress", "pending_review")
DEFAULT_MAX_CONCURRENT = 20  # agent_workloads.max_concurrent_assignments default
AUTO_ASSIGN_ATTEMPTS = 3  # candidates tried when the chosen one filled up meanwhile
MAX_PRIORITY_BOOST = 50
# payment_status values meaning nothing is left to pay (free = not_required).
SETTLED_PAYMENT_STATUSES: tuple = ("completed", "not_required")
# Statuses after an approval, from which an attended appointment closes the file.
APPROVED_STATUSES: tuple = ("DOSSIER_VALIDE", "CITA_SCHEDULED", "IN_PROGRESS")
TERMINAL_STATUSES: tuple = ("COMPLETED", "REJECTED", "CANCELLED", "EXPIRED")

_LOCK_TIMEOUT = "5s"
_STATEMENT_TIMEOUT = "20s"


class TransitionError(Exception):
    """A transition refused under the row lock. ``http_status`` maps to the API."""

    def __init__(self, code: str, detail: str, http_status: int = 409):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.http_status = http_status


@dataclass(frozen=True)
class LockedRequest:
    id: UUID
    reference: Optional[str]
    status: str
    workflow_code: Optional[str]
    entity_code: Optional[str]
    entity_location_id: Optional[UUID]
    user_id: Optional[UUID]
    assigned_to: Optional[UUID]
    escalated: bool
    escalated_by: Optional[UUID]
    batch_id: Optional[UUID]
    cita_date: Any
    form_data: Any
    solicitud_type: Optional[str] = None


@dataclass(frozen=True)
class AgentRef:
    profile_id: UUID
    user_id: UUID
    name: str


@dataclass(frozen=True)
class DecisionResult:
    request: LockedRequest
    previous_status: str
    new_status: str


# ── low-level helpers (call inside a transaction, after _lock) ───────────────

async def lock_request(conn: asyncpg.Connection, request_id: UUID) -> LockedRequest:
    await conn.execute(f"SET LOCAL lock_timeout = '{_LOCK_TIMEOUT}'")
    await conn.execute(f"SET LOCAL statement_timeout = '{_STATEMENT_TIMEOUT}'")
    row = await conn.fetchrow(
        """
        SELECT id, reference, status::text AS status, workflow_code, entity_code,
               entity_location_id, user_id, assigned_to,
               COALESCE(escalated, false) AS escalated, escalated_by,
               batch_id, cita_date, form_data, solicitud_type
        FROM service_requests
        WHERE id = $1
        FOR UPDATE
        """,
        request_id,
    )
    if not row:
        raise TransitionError("not_found", "Service request not found", 404)
    return LockedRequest(**dict(row))


# Deliberate actions by which another person took charge of an escalation
# (a workload rebalance is a mass move, never a decision on the file).
_ESCALATION_HANDLED_ACTIONS = ("escalation_resolved", "escalation_assigned", "reassigned",
                               "bulk_reassigned")


async def _open_escalators(conn: asyncpg.Connection, sr: LockedRequest) -> set:
    """Everyone who escalated the request while no other person has taken
    charge since (every escalation, not only the last: A escalates, it
    expires, B re-escalates, A is still barred). An SLA expiry clears
    service_requests.escalated_by but resolves nothing. System actions
    (performed_by NULL) never take charge."""
    rows = await conn.fetch(
        """
        SELECT DISTINCT e.performed_by FROM service_request_history e
        WHERE e.service_request_id = $1 AND e.action = 'escalated' AND e.performed_by IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM service_request_history h
              WHERE h.service_request_id = $1 AND h.performed_at >= e.performed_at
                AND h.action = ANY($2::text[])
                AND h.performed_by IS NOT NULL AND h.performed_by <> e.performed_by
          )
        """,
        sr.id, list(_ESCALATION_HANDLED_ACTIONS),
    )
    escalators = {str(r["performed_by"]) for r in rows}
    if sr.escalated and sr.escalated_by is not None:  # current one, even without history
        escalators.add(str(sr.escalated_by))
    return escalators


async def _check_escalation_handler(conn: asyncpg.Connection, sr: LockedRequest,
                                    actor_user_id: Optional[UUID],
                                    target_user_id: Optional[UUID] = None,
                                    automatic: bool = False) -> set:
    """Four-eyes: whoever escalated a request, and nobody else took charge
    since, never handles it (decide, assign, resolve; 403), even as a
    supervisor or admin, nor gets it back from an automatic move (409: system
    actor or workload rebalance). A person who assigns it back to them takes
    charge of the escalation, as a resolution does. Returns the escalators
    (they are told of the outcome, P8-6c)."""
    escalators = await _open_escalators(conn, sr)
    if not escalators:
        return escalators
    if actor_user_id is not None and str(actor_user_id) in escalators:
        raise TransitionError("own_escalation",
                              "You escalated this request: another supervisor must handle it", 403)
    if (automatic or actor_user_id is None) and target_user_id is not None \
            and str(target_user_id) in escalators:
        raise TransitionError("escalator_excluded",
                              "The agent who escalated this request cannot get it back automatically")
    return escalators


def _notice(sr: LockedRequest, **extra: Any) -> Dict[str, Any]:
    """Display data of a staff notification (the client renders the text)."""
    return {"reference": sr.reference, "workflow_code": sr.workflow_code,
            **{k: v for k, v in extra.items() if v is not None}}


def _require_status(sr: LockedRequest, allowed: Sequence[str]) -> None:
    if sr.status not in allowed:
        raise TransitionError(
            "status_changed",
            f"Request is '{sr.status}'; allowed: {', '.join(allowed)}",
        )


async def resolve_agent(conn: asyncpg.Connection, agent_profile_id: UUID) -> AgentRef:
    row = await conn.fetchrow(
        """
        SELECT ap.id, ap.user_id,
               COALESCE(u.full_name, u.first_name || ' ' || u.last_name, u.email) AS name
        FROM agent_profiles ap
        JOIN users u ON u.id = ap.user_id
        WHERE ap.id = $1 AND ap.is_active = true
        """,
        agent_profile_id,
    )
    if not row:
        raise TransitionError("agent_not_found", "Target agent not found or inactive", 404)
    return AgentRef(profile_id=row["id"], user_id=row["user_id"], name=row["name"] or "")


async def agent_for_user(conn: asyncpg.Connection, user_id: UUID) -> Optional[AgentRef]:
    profile_id = await conn.fetchval(
        "SELECT id FROM agent_profiles WHERE user_id = $1 AND is_active = true", user_id
    )
    return await resolve_agent(conn, profile_id) if profile_id else None


async def ensure_queue_row(conn: asyncpg.Connection, sr: LockedRequest) -> UUID:
    """The request's single queue row (UNIQUE(item_type, item_id)), created if
    missing with the same priority / SLA rules as a normal submission."""
    queue_id = await conn.fetchval(
        "SELECT id FROM agent_work_queue WHERE item_type = $1 AND item_id = $2",
        ITEM_TYPE, sr.id,
    )
    if queue_id:
        return queue_id
    from app.modules.service_requests.services.agent_queue_service import agent_queue_service

    item = await agent_queue_service.add_to_queue(
        db=conn,
        service_request_id=sr.id,
        workflow_code=sr.workflow_code or "",
        entity_code=sr.entity_code or "",
    )
    return item["id"]


async def _set_queue(
    conn: asyncpg.Connection,
    sr: LockedRequest,
    *,
    status: str,
    assigned_to: Optional[UUID],
    completed_by: Optional[UUID] = None,
    escalated: bool = False,
    escalated_by: Optional[UUID] = None,
    escalation_reason: Optional[str] = None,
    priority_boost: int = 0,
) -> None:
    queue_id = await ensure_queue_row(conn, sr)
    await conn.execute(
        """
        UPDATE agent_work_queue
        SET status = $2::text,
            assigned_to = $3,
            assigned_at = CASE WHEN $3::uuid IS NULL THEN NULL
                               WHEN assigned_to IS DISTINCT FROM $3::uuid THEN NOW()
                               ELSE assigned_at END,
            completed_at = CASE WHEN $2::text IN ('completed', 'cancelled') THEN NOW() ELSE NULL END,
            completed_by = CASE WHEN $2::text IN ('completed', 'cancelled') THEN $4::uuid ELSE NULL END,
            escalated = $5::boolean,
            escalated_at = CASE WHEN $5::boolean THEN NOW() ELSE NULL END,
            escalated_by = CASE WHEN $5::boolean THEN $6::uuid ELSE NULL END,
            escalation_reason = CASE WHEN $5::boolean THEN $7::text ELSE NULL END,
            priority_score = priority_score + $8::int,
            updated_at = NOW()
        WHERE id = $1
        """,
        queue_id, status, assigned_to, completed_by, escalated, escalated_by,
        escalation_reason, priority_boost,
    )


async def _close_assignments(
    conn: asyncpg.Connection,
    request_id: UUID,
    status: str,
    *,
    note: Optional[str] = None,
    reassigned_to: Optional[UUID] = None,
    reason: Optional[str] = None,
) -> List[UUID]:
    """Close every open assignment of the request; returns their agent profiles."""
    rows = await conn.fetch(
        """
        UPDATE assignments
        SET status = $2::text::assignment_status_enum,
            completed_at = CASE WHEN $2::text = 'completed' THEN NOW() ELSE completed_at END,
            reassigned_at = CASE WHEN $2::text = 'reassigned' THEN NOW() ELSE reassigned_at END,
            reassigned_to_profile_id = COALESCE($4::uuid, reassigned_to_profile_id),
            reassignment_reason = COALESCE($5::text::reassignment_reason_enum, reassignment_reason),
            notes = CASE WHEN $3::text IS NULL THEN notes
                         ELSE concat_ws(E'\n', notes, $3::text) END,
            updated_at = NOW()
        WHERE item_id = $1 AND item_type = 'service_request'
          AND status::text = ANY($6::text[])
        RETURNING agent_profile_id
        """,
        request_id, status, note, reassigned_to, reason, list(OPEN_ASSIGNMENT_STATUSES),
    )
    return [r["agent_profile_id"] for r in rows]


async def _open_assignment(
    conn: asyncpg.Connection,
    request_id: UUID,
    agent: AgentRef,
    *,
    method: str,
    assigned_by: Optional[UUID] = None,
    note: Optional[str] = None,
) -> UUID:
    await _lock_workload(conn, agent)
    return await conn.fetchval(
        """
        INSERT INTO assignments (item_id, item_type, agent_profile_id, assigned_by_profile_id,
                                 assignment_method, status, notes)
        VALUES ($1, 'service_request', $2, $3, $4::assignment_method_enum,
                'assigned', $5)
        RETURNING id
        """,
        request_id, agent.profile_id, assigned_by, method, note,
    )


async def _lock_workload(conn: asyncpg.Connection, agent: AgentRef) -> int:
    """Serialise assignments per agent: concurrent dispatchers queue up on the
    agent's workload row (created when missing, so the lock always exists).
    Returns the agent's hard capacity."""
    await conn.execute(
        """INSERT INTO agent_workloads (agent_profile_id, agent_id) VALUES ($1, $2)
           ON CONFLICT (agent_profile_id) DO NOTHING""",
        agent.profile_id, agent.user_id,
    )
    return await conn.fetchval(
        "SELECT COALESCE(max_concurrent_assignments, $2) FROM agent_workloads"
        " WHERE agent_profile_id = $1 FOR UPDATE",
        agent.profile_id, DEFAULT_MAX_CONCURRENT,
    )


async def _has_capacity(conn: asyncpg.Connection, agent: AgentRef) -> bool:
    """Under the workload lock: the agent holds fewer active files than their
    capacity (the selection reads the load outside the transaction, so two
    dispatchers could both pick the last free slot)."""
    capacity = await _lock_workload(conn, agent)
    active = await conn.fetchval(
        "SELECT count(*) FROM assignments WHERE agent_profile_id = $1 AND status IN ('assigned', 'in_progress')",
        agent.profile_id,
    )
    return active < capacity


async def _history(
    conn: asyncpg.Connection,
    request_id: UUID,
    action: str,
    previous_status: Optional[str],
    new_status: Optional[str],
    performed_by: Optional[UUID],
    comment: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO service_request_history
            (service_request_id, action, previous_status, new_status, performed_by, comment, details)
        VALUES ($1, $2, $3::service_request_status_enum, $4::service_request_status_enum,
                $5, $6, $7::jsonb)
        """,
        request_id, action, previous_status, new_status, performed_by, comment,
        json.dumps(details) if details is not None else None,
    )


async def _holds_request(conn: asyncpg.Connection, request_id: UUID, user_id: UUID) -> bool:
    return bool(await conn.fetchval(
        """
        SELECT 1 FROM agent_work_queue
        WHERE item_type = 'service_request' AND item_id = $1
          AND assigned_to = $2 AND status = 'assigned'
        """,
        request_id, user_id,
    ))


async def _record_feedback(conn: asyncpg.Connection, kind: str, agent_user_id: UUID,
                           workflow_code: Optional[str], processing_hours: float = 0) -> None:
    """Scoring feedback; a SAVEPOINT keeps a feedback error from aborting the
    transition (a caught SQL error would otherwise turn COMMIT into ROLLBACK)."""
    if not workflow_code:
        return
    try:
        from app.modules.assignment.services.assignment_feedback_service import feedback_service

        profile_id = await conn.fetchval(
            "SELECT id FROM agent_profiles WHERE user_id = $1 AND is_active = true", agent_user_id
        )
        if not profile_id:
            return
        async with conn.transaction():
            if kind == "completion":
                await feedback_service.record_completion(conn, profile_id, workflow_code, processing_hours)
            else:
                await feedback_service.record_escalation(conn, profile_id, workflow_code)
    except Exception as e:  # non-blocking by design
        logger.warning(f"Feedback recording failed (non-blocking): {e}")


async def request_dispatch(conn: asyncpg.Connection, sr: LockedRequest, *,
                           event_type: str = "REDISPATCH") -> None:
    """Ask the outbox to find an agent for an unassigned request.

    The outbox keeps one active row per request (pending/processing/completed):
    that row is reopened, so a released or expired request is picked up again
    by the same retrying, SKIP LOCKED processor that assigns new ones. A row
    still 'processing' is reopened too (the processor only marks a row
    completed if it is still 'processing'), so a release landing mid-run is
    not lost; a duplicate run is harmless (auto_assign re-checks under lock).
    ``event_type`` labels the row: SUBMITTED for a request entering review
    without a payment (free workflow), REDISPATCH otherwise.
    """
    reopened = await conn.fetchval(
        """
        UPDATE assignment_outbox
        SET status = 'pending', event_type = $2, retry_count = 0,
            next_retry_at = NOW(), processed_at = NULL, locked_at = NULL,
            last_error = NULL, updated_at = NOW()
        WHERE service_request_id = $1 AND status IN ('completed', 'processing')
        RETURNING id
        """,
        sr.id, event_type,
    )
    if reopened:
        return
    if not sr.workflow_code or not sr.entity_code:
        logger.error(f"Cannot dispatch SR {sr.id}: missing workflow_code/entity_code")
        return
    await conn.execute(
        """
        INSERT INTO assignment_outbox (event_type, service_request_id, workflow_code,
                                       entity_code, entity_location_id, status)
        VALUES ($5, $1, $2, $3, $4, 'pending')
        ON CONFLICT (service_request_id) WHERE status IN ('pending', 'processing', 'completed')
        DO NOTHING
        """,
        sr.id, sr.workflow_code, sr.entity_code, sr.entity_location_id, event_type,
    )


async def is_settled(conn: asyncpg.Connection, request_id: UUID) -> bool:
    """Nothing left to pay: paid (the request, or one of its payments completed
    or approved at the counter) or free (``payment_status = 'not_required'``)."""
    return bool(await conn.fetchval(
        """
        SELECT COALESCE(sr.payment_status = ANY($2::text[]), false)
               OR EXISTS(SELECT 1 FROM service_payments sp
                         WHERE sp.service_request_id = sr.id
                           AND sp.workflow_status IN ('completed', 'approved_by_agent'))
        FROM service_requests sr WHERE sr.id = $1
        """,
        request_id, list(SETTLED_PAYMENT_STATUSES),
    ))


async def zero_fixed_tariff(conn: asyncpg.Connection, workflow_code: str, solicitud_type: str) -> bool:
    """Positive signal that a DB-configured (generic) workflow is free: its
    effective tariff row is FIXED with amount 0 AND the total with supplements
    is 0. Fail-closed: no row, another tariff type (a PERCENTAGE at 0 is
    computed later from the file) or any non-zero total means paid; errors
    propagate. Never inferred from tariff_service.calculate, which returns 0
    for a missing tariff or a calculation error."""
    row = await conn.fetchrow(
        """
        SELECT tariff_type, amount FROM workflow_tariffs
        WHERE workflow_code = $1 AND solicitud_type = $2 AND is_active = TRUE
          AND effective_from <= CURRENT_DATE
          AND (effective_to IS NULL OR effective_to > CURRENT_DATE)
        ORDER BY effective_from DESC
        LIMIT 1
        """,
        workflow_code, solicitud_type,
    )
    if not row or row["tariff_type"] != "FIXED" or row["amount"] is None or row["amount"] != 0:
        return False
    total = await conn.fetchrow(
        "SELECT total_amount FROM get_workflow_tariff_total($1, $2)", workflow_code, solicitud_type
    )
    return bool(total) and total["total_amount"] is not None and total["total_amount"] == 0


# ── transitions ──────────────────────────────────────────────────────────────

async def compute_approve_status(conn: asyncpg.Connection, sr: LockedRequest) -> str:
    """COMPLETED when settled and (appointment booked or none required), else
    DOSSIER_VALIDE (an appointment is still to be booked, or a payment due)."""
    wf_needs_cita = bool(await conn.fetchval(
        "SELECT requires_appointment FROM workflows WHERE code = $1", sr.workflow_code
    ))
    if await is_settled(conn, sr.id) and (sr.cita_date or not wf_needs_cita):
        return "COMPLETED"
    return "DOSSIER_VALIDE"


async def submit_for_review(
    conn: asyncpg.Connection,
    request_id: UUID,
    *,
    citizen_user_id: UUID,
) -> DecisionResult:
    """The citizen hands the file to review.

    * From DOCUMENTS_REQUIRED (documents supplied again): back to the agent who
      asked for them (queue 'assigned' to them, their assignment never closed);
      a file nobody holds any more (released while waiting) is dispatched.
    * From DRAFT: only a free request, checked here under the row lock with a
      positive, fail-closed signal (free_of_charge.is_free_of_charge: a tariff
      explicitly configured at 0, never a computed total of 0). A paid request
      enters review through its payment (PAID -> outbox), never here:
      approving an unpaid file would let it complete without paying.
    """
    async with conn.transaction():
        sr = await lock_request(conn, request_id)
        if str(sr.user_id) != str(citizen_user_id):
            raise TransitionError("forbidden", "Access denied", 403)
        _require_status(sr, ("DRAFT", "DOCUMENTS_REQUIRED"))
        previous = sr.status
        if previous == "DRAFT":
            from .free_of_charge import is_free_of_charge

            if not await is_free_of_charge(conn, sr.workflow_code, sr.solicitud_type):
                raise TransitionError(
                    "payment_required",
                    "This request must be paid before review (prepare-payment, then pay).",
                    402,
                )
            await conn.execute(
                """
                UPDATE service_requests
                SET base_amount = 0, supplements_amount = 0, penalties_amount = 0,
                    total_amount = 0, payment_status = 'not_required', updated_at = NOW()
                WHERE id = $1
                """,
                request_id,
            )
        await conn.execute(
            """
            UPDATE service_requests
            SET status = 'SUBMITTED', submitted_at = COALESCE(submitted_at, NOW()), updated_at = NOW()
            WHERE id = $1
            """,
            request_id,
        )
        action = "documents_resubmitted" if previous == "DOCUMENTS_REQUIRED" else "submitted"
        await _history(conn, request_id, action, previous, "SUBMITTED", citizen_user_id,
                       "User submitted request")
        holder = await agent_for_user(conn, sr.assigned_to) if sr.assigned_to else None
        if holder:
            await _set_queue(conn, sr, status="assigned", assigned_to=holder.user_id)
        else:
            if sr.assigned_to:  # holder deactivated meanwhile: the file goes back to the pool
                await _close_assignments(conn, request_id, "cancelled", note="holder inactive")
                await conn.execute(
                    "UPDATE service_requests SET assigned_to = NULL, assigned_at = NULL WHERE id = $1",
                    request_id,
                )
            await _set_queue(conn, sr, status="pending", assigned_to=None)
            await request_dispatch(conn, sr, event_type="SUBMITTED")
        return DecisionResult(sr, previous, "SUBMITTED")


async def complete_appointment(
    conn: asyncpg.Connection,
    reservation_id: UUID,
    *,
    actor_user_id: UUID,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """The citizen was attended. The appointment is a fact, closing the file
    is a decision: the file is closed only if it was approved and nothing is
    left to pay. A file still under review must be decided first (otherwise
    the appointment would complete it without any decision, its queue row and
    assignment left open); a file approved but unpaid must be paid first."""
    request_id = await conn.fetchval(
        "SELECT service_request_id FROM appointment_reservations WHERE id = $1", reservation_id
    )
    if not request_id:
        raise TransitionError("not_found", "Reservation not found", 404)
    async with conn.transaction():
        # Same lock order as every transition: the request row first.
        sr = await lock_request(conn, request_id)
        res = await conn.fetchrow(
            "SELECT status FROM appointment_reservations WHERE id = $1 FOR UPDATE", reservation_id
        )
        if res["status"] == "completed":
            raise TransitionError("already_completed", "Appointment already completed")
        if res["status"] == "cancelled":
            raise TransitionError("cancelled", "Cannot complete a cancelled appointment")
        closes_file = sr.status in APPROVED_STATUSES
        if sr.status not in TERMINAL_STATUSES and not closes_file:
            raise TransitionError(
                "decision_pending",
                f"Request is '{sr.status}': it must be approved before its appointment is completed.",
            )
        if closes_file and not await is_settled(conn, sr.id):
            raise TransitionError("payment_pending", "Request approved but not paid yet.")
        await conn.execute(
            """
            UPDATE appointment_reservations
            SET status = 'completed', completed_at = NOW(), completed_by = $2,
                completion_notes = $3, updated_at = NOW()
            WHERE id = $1
            """,
            reservation_id, actor_user_id, notes,
        )
        new_status = sr.status
        if closes_file:
            new_status = "COMPLETED"
            await conn.execute(
                "UPDATE service_requests SET status = 'COMPLETED', completed_at = COALESCE(completed_at, NOW()), "
                "updated_at = NOW() WHERE id = $1",
                sr.id,
            )
        await _history(conn, sr.id, "appointment_completed", sr.status, new_status, actor_user_id,
                       notes or "Appointment completed")
        return {"service_request_id": sr.id, "previous_status": sr.status, "new_status": new_status}


async def decide(
    conn: asyncpg.Connection,
    request_id: UUID,
    *,
    actor_user_id: UUID,
    decision: str,
    as_supervisor: bool,
    comment: Optional[str] = None,
    rejection_reason: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> DecisionResult:
    """approve / reject / request_documents.

    Agent: must hold the request (queue assigned to them) and it must not be
    escalated. Supervisor: the request must be escalated, and not by the
    supervisor themself (four-eyes, checked under the row lock).
    """
    if decision not in ("approve", "reject", "request_documents"):
        raise TransitionError("bad_decision", f"Unknown decision '{decision}'", 400)
    if as_supervisor and decision == "request_documents":
        raise TransitionError("bad_decision", "Supervisors assign the request to ask for documents", 400)

    async with conn.transaction():
        sr = await lock_request(conn, request_id)
        _require_status(sr, REVIEW_STATUSES)
        escalators: set = set()
        if as_supervisor:
            if not sr.escalated:
                raise TransitionError("not_escalated", "Service request is not escalated")
            escalators = await _check_escalation_handler(conn, sr, actor_user_id)
        else:
            if sr.escalated:
                raise TransitionError("escalated", "Cannot process escalated request. Awaiting supervisor decision.")
            if not await _holds_request(conn, request_id, actor_user_id):
                raise TransitionError("not_assigned", "This request is not assigned to you", 403)
            await _check_escalation_handler(conn, sr, actor_user_id)

        previous = sr.status
        clear_escalation = """
            escalated = false, escalated_at = NULL, escalated_by = NULL, escalation_reason = NULL,
            escalation_sla_warning_sent = false, escalation_sla_escalated = false,"""

        if decision == "request_documents":
            new_status = "DOCUMENTS_REQUIRED"
            await conn.execute(
                "UPDATE service_requests SET status = 'DOCUMENTS_REQUIRED', updated_at = NOW() WHERE id = $1",
                request_id,
            )
            await _history(conn, request_id, "documents_required", previous, new_status,
                           actor_user_id, comment, details or {})
            # Same agent gets the dossier back on re-submission (continuity + SLA);
            # the assignment stays open on them.
            await _set_queue(conn, sr, status="waiting_documents", assigned_to=actor_user_id)
            return DecisionResult(sr, previous, new_status)

        if decision == "approve":
            new_status = await compute_approve_status(conn, sr)
            await conn.execute(
                f"""
                UPDATE service_requests
                SET status = $2::service_request_status_enum, {clear_escalation if as_supervisor else ''}
                    validated_at = NOW(), updated_at = NOW()
                WHERE id = $1
                """,
                request_id, new_status,
            )
        else:
            new_status = "REJECTED"
            await conn.execute(
                f"""
                UPDATE service_requests
                SET status = 'REJECTED', rejection_reason = $2, {clear_escalation if as_supervisor else ''}
                    validated_at = NOW(), updated_at = NOW()
                WHERE id = $1
                """,
                request_id, rejection_reason,
            )

        if as_supervisor:
            action = "supervisor_approve" if decision == "approve" else "supervisor_reject"
            history_comment = comment or (rejection_reason if decision == "reject" else action)
        else:
            action = "status_change"
            history_comment = comment
            if decision == "reject":
                history_comment = rejection_reason if not comment else f"{rejection_reason}\n---\n{comment}"
        await _history(conn, request_id, action, previous, new_status, actor_user_id, history_comment,
                       details)

        processing_hours = await conn.fetchval(
            """
            SELECT EXTRACT(EPOCH FROM (NOW() - assigned_at)) / 3600 FROM agent_work_queue
            WHERE item_type = 'service_request' AND item_id = $1
            """,
            request_id,
        )
        await _set_queue(conn, sr, status="completed", assigned_to=sr.assigned_to,
                         completed_by=actor_user_id)
        await _close_assignments(conn, request_id, "completed",
                                 note=f"decision: {decision}" + (" (supervisor)" if as_supervisor else ""))
        if not as_supervisor:
            await _record_feedback(conn, "completion", actor_user_id, sr.workflow_code,
                                   float(processing_hours or 0))
        else:
            await staff_notifications.notify(
                conn, escalators, "escalation_decided", request_id=request_id, exclude=[actor_user_id],
                payload=_notice(sr, decision=decision, new_status=new_status,
                                actor_name=await staff_notifications.user_name(conn, actor_user_id)))
        return DecisionResult(sr, previous, new_status)


async def assign(
    conn: asyncpg.Connection,
    request_id: UUID,
    *,
    target: AgentRef,
    actor_user_id: Optional[UUID],
    actor_profile_id: Optional[UUID] = None,
    method: str = "manual",
    reason: str = "supervisor_decision",
    escalated: Optional[bool] = False,
    history_action: str = "reassigned",
    comment: Optional[str] = None,
) -> UUID:
    """Give the request to ``target`` (takeover, reassign, rebalance, escalation
    assign/resolve). ``escalated``: True = only an escalated request, False =
    only a non-escalated one, None = either. A waiting-for-documents request
    stays waiting, for the new agent. Returns the new assignment id."""
    async with conn.transaction():
        sr = await lock_request(conn, request_id)
        _require_status(sr, REASSIGNABLE_STATUSES)
        if escalated is True and not sr.escalated:
            raise TransitionError("not_escalated", "Service request is not escalated")
        if escalated is False and sr.escalated:
            raise TransitionError("escalated", "Escalated request: assign it from the escalations view")
        escalators = await _check_escalation_handler(conn, sr, actor_user_id, target.user_id,
                                                     automatic=reason == "workload_imbalance")

        waiting = sr.status == "DOCUMENTS_REQUIRED"
        await _close_assignments(conn, request_id, "reassigned",
                                 reassigned_to=target.profile_id, reason=reason, note=comment)
        assignment_id = await _open_assignment(conn, request_id, target, method=method,
                                               assigned_by=actor_profile_id, note=comment)
        await conn.execute(
            """
            UPDATE service_requests
            SET assigned_to = $2, assigned_at = NOW(), escalated = false,
                escalation_sla_warning_sent = false, escalation_sla_escalated = false,
                updated_at = NOW()
            WHERE id = $1
            """,
            request_id, target.user_id,
        )
        await _set_queue(conn, sr, status="waiting_documents" if waiting else "assigned",
                         assigned_to=target.user_id)
        await _history(conn, request_id, history_action, sr.status, sr.status, actor_user_id,
                       comment or history_action,
                       {"assigned_to": str(target.user_id), "agent_profile_id": str(target.profile_id),
                        "previous_assignee": str(sr.assigned_to) if sr.assigned_to else None})
        # deliberate moves only: auto_assign does not come through here
        actor_name = await staff_notifications.user_name(conn, actor_user_id)
        await staff_notifications.notify(
            conn, [target.user_id], "request_assigned", request_id=request_id, exclude=[actor_user_id],
            payload=_notice(sr, actor_name=actor_name, escalated=sr.escalated or None,
                            returned=(history_action == "escalation_resolved") or None))
        if sr.escalated:
            await staff_notifications.notify(
                conn, escalators, "escalation_decided", request_id=request_id,
                exclude=[actor_user_id, target.user_id],
                payload=_notice(sr, decision="assigned", actor_name=actor_name, assignee_name=target.name))
        return assignment_id


async def return_to_escalator(conn: asyncpg.Connection, request_id: UUID, *,
                              actor_user_id: UUID, actor_profile_id: Optional[UUID],
                              notes: str) -> AgentRef:
    """Resolve an escalation by handing the request back to the agent who
    escalated it (if still active)."""
    escalated_by = await conn.fetchval(
        "SELECT escalated_by FROM service_requests WHERE id = $1 AND escalated = true", request_id
    )
    if not escalated_by:
        raise TransitionError("not_escalated", "Service request is not escalated")
    target = await agent_for_user(conn, escalated_by)
    if not target:
        raise TransitionError("escalator_unavailable",
                              "The agent who escalated is no longer active: assign another agent")
    await assign(conn, request_id, target=target, actor_user_id=actor_user_id,
                 actor_profile_id=actor_profile_id, escalated=True,
                 history_action="escalation_resolved", comment=notes)
    return target


async def release(conn: asyncpg.Connection, request_id: UUID, *, agent_user_id: UUID,
                  reason: Optional[str] = None) -> LockedRequest:
    """The agent hands the request back: it goes to another agent via the outbox
    (the releasing agent is excluded through their cancelled assignment)."""
    async with conn.transaction():
        sr = await lock_request(conn, request_id)
        _require_status(sr, REVIEW_STATUSES)
        if sr.escalated or not await _holds_request(conn, request_id, agent_user_id):
            raise TransitionError("not_assigned", "This request is not assigned to you", 403)
        await _close_assignments(conn, request_id, "cancelled",
                                 note=f"released by agent: {reason or 'no reason'}")
        await conn.execute(
            "UPDATE service_requests SET assigned_to = NULL, assigned_at = NULL, updated_at = NOW() WHERE id = $1",
            request_id,
        )
        await _set_queue(conn, sr, status="pending", assigned_to=None)
        await _history(conn, request_id, "released", sr.status, sr.status, agent_user_id,
                       reason or "released")
        await request_dispatch(conn, sr)
        return sr


async def unassign(conn: asyncpg.Connection, request_id: UUID, *, actor_user_id: UUID,
                   reason: Optional[str] = None) -> LockedRequest:
    """A supervisor takes the request away from its agent: it goes back to
    dispatch, which skips that agent (their assignment is cancelled). An
    escalated request is handled from the escalations view."""
    async with conn.transaction():
        sr = await lock_request(conn, request_id)
        _require_status(sr, REVIEW_STATUSES)
        if sr.escalated:
            raise TransitionError("escalated", "Escalated request: handle it from the escalations view")
        if not sr.assigned_to:
            raise TransitionError("not_assigned", "Service request is not assigned")
        await _close_assignments(conn, request_id, "cancelled",
                                 note=f"unassigned by supervisor: {reason or 'no reason'}")
        await conn.execute(
            "UPDATE service_requests SET assigned_to = NULL, assigned_at = NULL, updated_at = NOW() WHERE id = $1",
            request_id,
        )
        await _set_queue(conn, sr, status="pending", assigned_to=None)
        await _history(conn, request_id, "unassigned", sr.status, sr.status, actor_user_id,
                       reason or "unassigned by supervisor",
                       {"previous_assignee": str(sr.assigned_to)})
        await request_dispatch(conn, sr)
        return sr


@dataclass
class ReleasedWork:
    """Outcome of ``release_agent_work``."""
    released: List[UUID]
    escalated_kept: List[UUID]
    other_items: int


async def release_agent_work(conn: asyncpg.Connection, agent_profile_id: UUID, *,
                             actor_user_id: Optional[UUID], reason: str) -> ReleasedWork:
    """The agent left (deactivated) or is unavailable: every service request
    they hold goes back to the pool. Files under review are dispatched again;
    a file waiting for the citizen loses its holder and is dispatched on
    re-submission. The assignments close as reassigned / agent_unavailable,
    not cancelled, so the agent is not barred from these files on return.
    Escalations they hold as decider and non-request items (obligations) are
    reported, not moved: a supervisor decides."""
    user_id = await conn.fetchval("SELECT user_id FROM agent_profiles WHERE id = $1", agent_profile_id)
    held = await conn.fetch(
        """
        SELECT DISTINCT item_id FROM assignments
        WHERE agent_profile_id = $1 AND item_type = 'service_request' AND status::text = ANY($2::text[])
        """,
        agent_profile_id, list(OPEN_ASSIGNMENT_STATUSES),
    )
    released: List[UUID] = []
    escalated_kept: List[UUID] = []
    for row in held:
        request_id = row["item_id"]
        async with conn.transaction():
            sr = await lock_request(conn, request_id)
            if sr.assigned_to != user_id:
                # stale row (the file moved on): close it, nothing else to do
                await conn.execute(
                    """UPDATE assignments SET status = 'cancelled', notes = concat_ws(E'\n', notes, $3::text),
                              updated_at = NOW()
                       WHERE item_id = $1 AND agent_profile_id = $2 AND status::text = ANY($4::text[])""",
                    request_id, agent_profile_id, f"closed: holder changed ({reason})",
                    list(OPEN_ASSIGNMENT_STATUSES),
                )
                continue
            if sr.escalated:
                escalated_kept.append(request_id)
                continue
            await _close_assignments(conn, request_id, "reassigned", reason="agent_unavailable",
                                     note=f"agent unavailable: {reason}")
            await conn.execute(
                "UPDATE service_requests SET assigned_to = NULL, assigned_at = NULL, updated_at = NOW() WHERE id = $1",
                request_id,
            )
            waiting = sr.status == "DOCUMENTS_REQUIRED"
            await _set_queue(conn, sr, status="waiting_documents" if waiting else "pending", assigned_to=None)
            await _history(conn, request_id, "unassigned", sr.status, sr.status, actor_user_id,
                           f"agent unavailable: {reason}",
                           {"previous_assignee": str(user_id), "reason": "agent_unavailable"})
            if sr.status in REVIEW_STATUSES:
                await request_dispatch(conn, sr)
            released.append(request_id)
    other_items = await conn.fetchval(
        """SELECT count(*) FROM assignments
           WHERE agent_profile_id = $1 AND item_type <> 'service_request' AND status::text = ANY($2::text[])""",
        agent_profile_id, list(OPEN_ASSIGNMENT_STATUSES),
    )
    logger.info(f"Released {len(released)} requests of agent_profile {agent_profile_id} ({reason}); "
                f"{len(escalated_kept)} escalations and {other_items} other items kept")
    return ReleasedWork(released, escalated_kept, other_items)


async def escalate(conn: asyncpg.Connection, request_id: UUID, *, agent_user_id: UUID,
                   reason: str, priority_boost: int) -> LockedRequest:
    """Hand the request to the supervisors. Queue priority rises by the
    configured QUEUE_ESCALATION_BOOST plus the agent's extra boost (0..50)."""
    from app.config import get_settings

    extra = max(0, min(int(priority_boost), MAX_PRIORITY_BOOST))
    boost = get_settings().QUEUE_ESCALATION_BOOST + extra
    async with conn.transaction():
        sr = await lock_request(conn, request_id)
        if sr.escalated:
            raise TransitionError("already_escalated", "Service request already escalated")
        _require_status(sr, REVIEW_STATUSES)
        if not await _holds_request(conn, request_id, agent_user_id):
            raise TransitionError("not_assigned", "This request is not assigned to you", 403)
        await conn.execute(
            """
            UPDATE service_requests
            SET escalated = true, escalated_at = NOW(), escalated_by = $2, escalation_reason = $3,
                escalation_sla_warning_sent = false, escalation_sla_escalated = false,
                assigned_to = NULL,
                notes = COALESCE(notes, '') || E'\n[ESCALATED] ' || $3,
                updated_at = NOW()
            WHERE id = $1
            """,
            request_id, agent_user_id, reason,
        )
        await _set_queue(conn, sr, status="escalated", assigned_to=None, escalated=True,
                         escalated_by=agent_user_id, escalation_reason=reason, priority_boost=boost)
        await _close_assignments(conn, request_id, "cancelled", note="escalated to supervisor")
        await _history(conn, request_id, "escalated", sr.status, sr.status, agent_user_id, reason,
                       {"priority_boost": extra, "queue_boost": boost})
        await _record_feedback(conn, "escalation", agent_user_id, sr.workflow_code)
        recipients = await staff_notifications.escalation_recipients(
            conn, entity_code=sr.entity_code, workflow_code=sr.workflow_code,
            location_id=sr.entity_location_id, escalated_by=agent_user_id)
        await staff_notifications.notify(
            conn, recipients, "escalation_created", request_id=request_id,
            payload=_notice(sr, reason=(reason or "")[:200] or None,
                            actor_name=await staff_notifications.user_name(conn, agent_user_id)))
        return sr


async def expire_escalation(conn: asyncpg.Connection, request_id: UUID, *,
                            hours: int) -> Optional[LockedRequest]:
    """SLA expiry: nobody decided in time, the request goes back to dispatch.
    Returns None when the request was decided/assigned meanwhile."""
    async with conn.transaction():
        sr = await lock_request(conn, request_id)
        if not sr.escalated or sr.status not in REVIEW_STATUSES:
            return None
        await conn.execute(
            """
            UPDATE service_requests
            SET escalated = false, escalated_at = NULL, escalated_by = NULL, escalation_reason = NULL,
                escalation_sla_warning_sent = false, escalation_sla_escalated = false,
                assigned_to = NULL, assigned_at = NULL, updated_at = NOW()
            WHERE id = $1
            """,
            request_id,
        )
        await _set_queue(conn, sr, status="pending", assigned_to=None)
        await _history(conn, request_id, "escalation_sla_expired", sr.status, sr.status, None,
                       f"Escalation expired after {hours}h without resolution",
                       {"original_escalated_by": str(sr.escalated_by) if sr.escalated_by else None})
        await request_dispatch(conn, sr)
        await staff_notifications.notify(conn, [sr.escalated_by], "escalation_expired", request_id=request_id,
                                         payload=_notice(sr, hours=hours))
        return sr


async def close_work(conn: asyncpg.Connection, request_id: UUID, *, by_user_id: Optional[UUID],
                     note: str) -> None:
    """Request left the review stage without a decision (citizen cancel, expiry):
    close its queue row and open assignments. Call inside the caller's
    transaction, after the status change."""
    sr = await lock_request(conn, request_id)
    await conn.execute(
        """
        UPDATE agent_work_queue
        SET status = 'cancelled', completed_at = NOW(), completed_by = $2, updated_at = NOW()
        WHERE item_type = 'service_request' AND item_id = $1
          AND status NOT IN ('completed', 'cancelled')
        """,
        sr.id, by_user_id,
    )
    await _close_assignments(conn, request_id, "cancelled", note=note)


# ── auto-assignment ──────────────────────────────────────────────────────────

# service_request_priority_enum -> the 1-10 scale of assignments.priority_level
# and of the rules' min_priority condition.
PRIORITY_LEVEL = {"LOW": 3, "NORMAL": 5, "HIGH": 7, "URGENT": 9}


async def excluded_profiles(conn: asyncpg.Connection, request_id: UUID) -> List[UUID]:
    """Agents who gave the request back (released or escalated it)."""
    rows = await conn.fetch(
        """
        SELECT DISTINCT agent_profile_id FROM assignments
        WHERE item_id = $1 AND item_type = 'service_request' AND status = 'cancelled'
        """,
        request_id,
    )
    return [r["agent_profile_id"] for r in rows]


async def batch_holders(conn: asyncpg.Connection, request_id: UUID, batch_id: UUID) -> List[UUID]:
    """Agents already handling other requests of the same batch, most recent
    first. A batch is one submitter's file: keeping it with one agent lets
    that agent decide it in one go (batch bulk decision acts only on the
    requests the agent holds). Only a preference: select_agent still applies
    eligibility, site, capacity and exclusions."""
    rows = await conn.fetch(
        """
        SELECT ap.id, MAX(o.assigned_at) AS last_at
        FROM service_requests o
        JOIN agent_profiles ap ON ap.user_id = o.assigned_to AND ap.is_active = true
        WHERE o.batch_id = $1 AND o.id <> $2 AND o.assigned_to IS NOT NULL
        GROUP BY ap.id
        ORDER BY last_at DESC NULLS LAST
        """,
        batch_id, request_id,
    )
    return [r["id"] for r in rows]


async def auto_assign(conn: asyncpg.Connection, request_id: UUID, *,
                      complexity_score: Optional[int] = None) -> Optional[AgentRef]:
    """Pick the best agent OUTSIDE any transaction (scoring may call an LLM),
    then assign under the row lock if the request is still unassigned."""
    from app.modules.assignment.services.auto_assignment_service import AutoAssignmentService

    sr_row = await conn.fetchrow(
        "SELECT workflow_code, entity_code, entity_location_id, batch_id, priority::text AS priority,"
        " total_amount FROM service_requests WHERE id = $1",
        request_id,
    )
    if not sr_row:
        return None
    exclude = await excluded_profiles(conn, request_id)
    preferred = await batch_holders(conn, request_id, sr_row["batch_id"]) if sr_row["batch_id"] else []
    item_data = {
        "workflow_code": sr_row["workflow_code"],
        "entity_code": sr_row["entity_code"],
        # a site supervisor's rules match on the site (P8-3b)
        "entity_location_id": str(sr_row["entity_location_id"]) if sr_row["entity_location_id"] else None,
        "amount": float(sr_row["total_amount"] or 0),
    }
    for _ in range(AUTO_ASSIGN_ATTEMPTS):
        profile_id = await AutoAssignmentService().select_agent(
            conn,
            item_id=request_id,
            item_type=ITEM_TYPE,
            item_data=dict(item_data),
            priority_level=PRIORITY_LEVEL.get(sr_row["priority"], PRIORITY_LEVEL["NORMAL"]),
            entity_code=sr_row["entity_code"],
            entity_location_id=sr_row["entity_location_id"],
            complexity_score=complexity_score,
            exclude_profile_ids=exclude,
            preferred_profile_ids=preferred,
        )
        if not profile_id:
            return None
        target = await resolve_agent(conn, profile_id)
        async with conn.transaction():
            sr = await lock_request(conn, request_id)
            if sr.assigned_to is not None or sr.escalated or sr.status not in REVIEW_STATUSES + ("PAID",):
                return None
            if await _has_capacity(conn, target):
                await _close_assignments(conn, request_id, "reassigned",
                                         reassigned_to=target.profile_id, reason="supervisor_decision")
                await _open_assignment(conn, request_id, target, method="auto")
                await conn.execute(
                    "UPDATE service_requests SET assigned_to = $2, assigned_at = NOW(), updated_at = NOW()"
                    " WHERE id = $1",
                    request_id, target.user_id,
                )
                await _set_queue(conn, sr, status="assigned", assigned_to=target.user_id)
                logger.info(f"Auto-assigned SR {request_id} to agent_profile {target.profile_id}")
                return target
        # filled up since the selection: try the next best agent
        logger.info(f"Agent {target.profile_id} full for SR {request_id}, trying another")
        exclude = list(exclude) + [target.profile_id]
        preferred = [p for p in preferred if p != target.profile_id]
    return None


_TRANSLATED = {
    "status_changed": "STATUS_CHANGED",
    "not_assigned": "NOT_ASSIGNED",
    "not_found": "REQUEST_NOT_FOUND",
    "agent_not_found": "AGENT_NOT_FOUND",
    "forbidden": "ACCESS_DENIED",
    "payment_required": "PAYMENT_REQUIRED",
    "decision_pending": "DECISION_PENDING",
    "payment_pending": "PAYMENT_PENDING",
    "already_completed": "ALREADY_PROCESSED",
    "own_escalation": "OWN_ESCALATION",
}


def http_error(exc: TransitionError):
    """API error for a refused transition: the translated error the routes
    already returned when one exists (same localized message for the UI),
    otherwise the transition's own detail, with the transition's status."""
    from fastapi import HTTPException

    from app.core.errors import ErrorCode, TranslatedException

    code = _TRANSLATED.get(exc.code)
    if code:
        return TranslatedException(ErrorCode[code], status_code=exc.http_status)
    return HTTPException(status_code=exc.http_status, detail=exc.detail)


__all__: Iterable[str] = (
    "AgentRef", "DecisionResult", "LockedRequest", "ReleasedWork", "TransitionError",
    "agent_for_user", "assign", "auto_assign", "batch_holders", "close_work",
    "complete_appointment", "compute_approve_status", "decide", "escalate",
    "excluded_profiles", "expire_escalation", "http_error", "is_settled",
    "release", "release_agent_work", "request_dispatch", "resolve_agent", "return_to_escalator",
    "submit_for_review", "unassign",
)
