"""
Workload Rebalance Service: the single rebalance used by the daily job, the
anomaly auto-correction, the monitoring trigger and the supervisor route.

- one rebalance at a time (session advisory lock): two runs computing on
  the same loads would move files back and forth;
- a file only moves to an agent who may hold it (site and own scope, the
  rule of ``agent_handles``): otherwise it would sit with someone who
  cannot open it until the SLA expires;
- each move is one ``request_transitions.assign`` (row lock + status guard):
  a file decided or moved meanwhile is skipped, never overwritten.
"""

import json
import logging
from typing import Any, Callable, Dict, List, Optional
from uuid import UUID

from app.core.agent_scope import agent_handles
from app.modules.service_requests.services import request_transitions as transitions

logger = logging.getLogger(__name__)

REBALANCE_LOCK = "workload-rebalance"


async def rebalance_entity_workload(
    entity_id: Optional[UUID],
    db,
    performed_by: Optional[UUID] = None,
    *,
    agent_condition: Optional[Callable[[str, list], str]] = None,
    actor_profile_id: Optional[UUID] = None,
    method: str = "auto",
) -> Dict[str, Any]:
    """
    Rebalance the agents of an entity (``entity_id``), of a supervisor's scope
    (``agent_condition``: SQL condition on the agent profile alias, appending
    its parameters) or of every entity (neither).

    Returns dict with reassignments_made, details, message, and ``busy`` when
    another rebalance holds the lock.
    """
    if not await db.fetchval("SELECT pg_try_advisory_lock(hashtext($1))", REBALANCE_LOCK):
        return {"reassignments_made": 0, "details": [], "message": "Rebalance already running", "busy": True}
    try:
        return await _rebalance(entity_id, db, performed_by, agent_condition, actor_profile_id, method)
    finally:
        await db.execute("SELECT pg_advisory_unlock(hashtext($1))", REBALANCE_LOCK)


def _specialist(agent, workflow_code) -> bool:
    specs = agent["specializations"]
    if isinstance(specs, str):  # jsonb comes back as text (no codec on the pool)
        try:
            specs = json.loads(specs)
        except ValueError:
            return False
    return bool(workflow_code) and isinstance(specs, list) and workflow_code in specs


async def _rebalance(entity_id, db, performed_by, agent_condition, actor_profile_id, method) -> Dict[str, Any]:
    # availability is on agent_workloads, not agent_profiles
    query = """
        SELECT
            ap.id as agent_profile_id,
            ap.user_id,
            ap.entity_location_id,
            u.full_name as agent_name,
            ap.specializations,
            COUNT(a.id) FILTER (WHERE a.status IN ('assigned', 'in_progress', 'pending_review')) as active_count
        FROM agent_profiles ap
        JOIN users u ON ap.user_id = u.id
        LEFT JOIN agent_workloads aw ON aw.agent_profile_id = ap.id
        LEFT JOIN assignments a ON a.agent_profile_id = ap.id
            AND a.status IN ('assigned', 'in_progress', 'pending_review')
        WHERE ap.is_active = true
            AND ap.is_supervisor = false
            AND COALESCE(aw.availability::text, 'available') = 'available'
    """
    params: list = []
    if entity_id:
        params.append(entity_id)
        query += f" AND ap.entity_id = ${len(params)}"
    if agent_condition is not None:
        query += f" AND {agent_condition('ap', params)}"

    query += (" GROUP BY ap.id, ap.user_id, ap.entity_location_id, u.full_name, ap.specializations"
              " ORDER BY active_count DESC")
    agents = await db.fetch(query, *params)

    if len(agents) < 2:
        return {"reassignments_made": 0, "details": [], "message": "Not enough agents"}

    from app.config import get_settings
    settings = get_settings()

    avg_load = sum(a['active_count'] for a in agents) / len(agents)
    overloaded = [a for a in agents if a['active_count'] > avg_load + settings.REBALANCE_OVERLOAD_OFFSET]
    underloaded = [a for a in agents if a['active_count'] < avg_load - settings.REBALANCE_UNDERLOAD_OFFSET]

    if not overloaded or not underloaded:
        return {"reassignments_made": 0, "details": [], "message": "Already balanced"}

    max_reassignments = settings.REBALANCE_MAX_REASSIGNMENTS_PER_RUN
    loads = {a['agent_profile_id']: a['active_count'] for a in underloaded}
    scopes: Dict[Any, Any] = {}
    details: List[Dict[str, str]] = []

    for over_agent in overloaded:
        if len(details) >= max_reassignments:
            break
        excess = int(over_agent['active_count'] - avg_load)
        if excess <= 0:
            continue

        # Mobility scoring: priority-based (sla_deadline is on agent_work_queue, not service_requests)
        # Use submitted_at + workflows.sla_hours as SLA pressure proxy
        movable = await db.fetch("""
            SELECT a.id, a.item_id,
                   sr.workflow_code, sr.entity_code, sr.entity_location_id,
                   CASE
                       WHEN sr.priority::text = 'URGENT' THEN $3::int
                       WHEN sr.priority::text = 'HIGH' THEN $4::int
                       WHEN sr.submitted_at IS NOT NULL AND w.sla_hours IS NOT NULL
                            AND sr.submitted_at + (w.sla_hours * interval '1 hour') < NOW() + INTERVAL '4 hours' THEN $5::int
                       WHEN sr.priority::text = 'NORMAL' THEN $6::int
                       ELSE $7::int
                   END as mobility_score
            FROM assignments a
            JOIN service_requests sr ON a.item_id = sr.id
            LEFT JOIN workflows w ON w.code = sr.workflow_code
            WHERE a.agent_profile_id = $1
                AND a.status = 'assigned'
                -- Only service requests: payment_validation / obligation_processing
                -- items carry a payment/obligation id in item_id and are routed
                -- by site and fee_type (service_payments.assigned_agent_id,
                -- license_obligations). Moving them here desynchronised those
                -- tables and wrote history rows against a non-request id.
                AND a.item_type = 'service_request'
                AND COALESCE(sr.escalated, false) = false
            ORDER BY mobility_score ASC, a.assigned_at ASC
            LIMIT $2
        """, over_agent['agent_profile_id'], excess,
            settings.REBALANCE_MOBILITY_URGENT,
            settings.REBALANCE_MOBILITY_HIGH,
            settings.REBALANCE_MOBILITY_SLA_PRESSURE,
            settings.REBALANCE_MOBILITY_NORMAL,
            settings.REBALANCE_MOBILITY_DEFAULT)

        for assignment in movable:
            if len(details) >= max_reassignments:
                break
            workflow = assignment['workflow_code']
            # specialists of the workflow first, then any agent who may hold it
            best_target = None
            for ua in sorted(underloaded, key=lambda ua: not _specialist(ua, workflow)):
                if loads[ua['agent_profile_id']] >= avg_load:
                    continue
                if await agent_handles(db, assignment, ua['entity_location_id'], ua['user_id'], scopes):
                    best_target = ua
                    break
            if not best_target:
                continue  # nobody underloaded may hold this file; another one may suit

            try:
                target_ref = await transitions.resolve_agent(db, best_target['agent_profile_id'])
                await transitions.assign(
                    db, assignment['item_id'], target=target_ref, actor_user_id=performed_by,
                    actor_profile_id=actor_profile_id,
                    method=method, reason="workload_imbalance", history_action="rebalanced",
                    comment=f"Workload rebalance: {over_agent['agent_name']} → {best_target['agent_name']}",
                )
            except transitions.TransitionError as exc:
                logger.info(f"Rebalance skipped {assignment['item_id']}: {exc.detail}")
                continue

            details.append({
                "from_agent": over_agent['agent_name'],
                "to_agent": best_target['agent_name'],
                "request_id": str(assignment['item_id']),
                "workflow_code": workflow or 'unknown',
            })
            loads[best_target['agent_profile_id']] += 1

    logger.info(f"Entity {entity_id}: {len(details)} assignments rebalanced")
    return {
        "reassignments_made": len(details),
        "details": details,
        "message": f"{len(details)} assignments rebalanced",
    }
