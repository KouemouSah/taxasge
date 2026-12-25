"""
Workload Rebalance Service
Extracted from supervisor_routes.py for reuse in cron jobs.

Author: Claude Code
Date: 2026-02-22
"""

import logging
from typing import Any, Dict, List, Optional
from uuid import UUID

from app.modules.service_requests.services import request_transitions as transitions

logger = logging.getLogger(__name__)


async def rebalance_entity_workload(
    entity_id: Optional[UUID],
    db,
    performed_by: Optional[UUID] = None,
) -> Dict[str, Any]:
    """
    Rebalance workload for a specific entity (or all if entity_id is None).

    Returns dict with reassignments_made, details, message.
    """
    # Get current workload distribution
    # availability is on agent_workloads, not agent_profiles
    query = """
        SELECT
            ap.id as agent_profile_id,
            ap.user_id,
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
        query += " AND ap.entity_id = $1"
        params.append(entity_id)

    query += " GROUP BY ap.id, ap.user_id, u.full_name, ap.specializations ORDER BY active_count DESC"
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

    under_loads = {a['agent_profile_id']: a['active_count'] for a in underloaded}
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
                   sr.workflow_code,
                   CASE
                       WHEN sr.priority::text = 'URGENT' THEN $3
                       WHEN sr.priority::text = 'HIGH' THEN $4
                       WHEN sr.submitted_at IS NOT NULL AND w.sla_hours IS NOT NULL
                            AND sr.submitted_at + (w.sla_hours * interval '1 hour') < NOW() + INTERVAL '4 hours' THEN $5
                       WHEN sr.priority::text = 'NORMAL' THEN $6
                       ELSE $7
                   END as mobility_score
            FROM assignments a
            LEFT JOIN service_requests sr ON a.item_id = sr.id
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
            best_target = None
            workflow = assignment.get('workflow_code')

            # Prefer underloaded agents who specialize in this workflow
            for ua in underloaded:
                current_load = under_loads.get(ua['agent_profile_id'], ua['active_count'])
                if current_load >= avg_load:
                    continue
                if workflow and ua.get('specializations'):
                    specs = ua['specializations'] if isinstance(ua['specializations'], list) else []
                    if workflow in specs:
                        best_target = ua
                        break

            # Fallback: any underloaded agent
            if not best_target:
                for ua in underloaded:
                    current_load = under_loads.get(ua['agent_profile_id'], ua['active_count'])
                    if current_load < avg_load:
                        best_target = ua
                        break

            if not best_target:
                break

            if len(details) >= max_reassignments:
                break

            # Transition service: row lock + status guard, queue / request /
            # assignment moved together (the old direct UPDATEs left the queue
            # on the previous agent, who kept deciding while the new one got 403).
            try:
                target_ref = await transitions.resolve_agent(db, best_target['agent_profile_id'])
                await transitions.assign(
                    db, assignment['item_id'], target=target_ref, actor_user_id=performed_by,
                    method="auto", reason="workload_imbalance", history_action="rebalanced",
                    comment=f"Auto-rebalance: {over_agent['agent_name']} → {best_target['agent_name']}",
                )
            except transitions.TransitionError as exc:
                logger.info(f"Auto-rebalance skipped {assignment['item_id']}: {exc.detail}")
                continue

            details.append({
                "from_agent": over_agent['agent_name'],
                "to_agent": best_target['agent_name'],
                "request_id": str(assignment['item_id']),
                "workflow_code": assignment.get('workflow_code') or 'unknown',
            })

            under_loads[best_target['agent_profile_id']] = under_loads.get(
                best_target['agent_profile_id'], best_target['active_count']
            ) + 1

    logger.info(f"Entity {entity_id}: {len(details)} assignments rebalanced")
    return {
        "reassignments_made": len(details),
        "details": details,
        "message": f"{len(details)} assignments rebalanced",
    }
