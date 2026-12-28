/**
 * Assignments Admin Types
 * Type definitions for assignment management
 *
 * @module assignments-admin/types
 *
 * BACKEND ALIGNMENT:
 * Routes: /api/v1/assignments (app/modules/assignment/api/assignment_routes.py)
 * Models: app/modules/assignment/models/assignment_history.py
 *
 * Assignment states: assigned → in_progress → pending_review → completed/cancelled/reassigned/rejected
 * Starting and completing belong to the assigned agent's own workflow screens:
 * the admin pages only reassign, cancel and edit open assignments.
 */

// =============================================================================
// ENUMS - Aligned with backend Pydantic models and database enums
// =============================================================================

/**
 * AssignmentStatus - assignment_status_enum
 */
export type AssignmentStatus =
  | 'assigned'
  | 'in_progress'
  | 'pending_review'
  | 'completed'
  | 'reassigned'
  | 'cancelled'
  | 'rejected'

/**
 * Statuses of an open assignment: the only ones the backend lets a supervisor
 * reassign, cancel or edit (priority, deadline, notes). Mirrors
 * request_transitions.OPEN_ASSIGNMENT_STATUSES.
 */
export const OPEN_ASSIGNMENT_STATUSES: readonly AssignmentStatus[] = [
  'assigned',
  'in_progress',
  'pending_review',
]

export function isOpenAssignment(status: AssignmentStatus): boolean {
  return OPEN_ASSIGNMENT_STATUSES.includes(status)
}

/**
 * AssignmentMethod - assignment_method_enum
 */
export type AssignmentMethod = 'auto' | 'manual' | 'self_assigned' | 'escalated'

/**
 * ItemType - polymorphic type of the assigned item (assignments.item_type)
 */
export type ItemType =
  | 'tax_declaration'
  | 'service_request'
  | 'service_payment'
  | 'other'

/**
 * ReassignmentReason - reassignment_reason_enum
 */
export type ReassignmentReason =
  | 'workload_imbalance'
  | 'agent_unavailable'
  | 'specialization_mismatch'
  | 'quality_issue'
  | 'deadline_missed'
  | 'agent_request'
  | 'supervisor_decision'
  | 'complexity_change'

/**
 * Priority level is an integer 1-10
 * - 1-3: Low, 4-6: Medium, 7-8: High, 9-10: Urgent
 */
export type PriorityLevel = number

// =============================================================================
// ASSIGNMENT MODEL - Aligned with backend Assignment
// =============================================================================

export interface Assignment {
  id: string

  item_id: string
  item_type: ItemType

  agent_profile_id: string
  agent_name?: string | null

  assigned_by_profile_id?: string | null
  assigned_by_name?: string | null

  status: AssignmentStatus
  assignment_method: AssignmentMethod

  priority_level: PriorityLevel

  assigned_at: string
  started_at?: string | null
  completed_at?: string | null
  deadline?: string | null

  deadline_met?: boolean | null
  processing_duration_hours?: number | null
  /** Quality score on a 0-10 scale */
  quality_score?: number | null

  auto_assignment_score?: number | null
  rule_applied_id?: string | null

  notes?: string | null
  validation_status?: string | null

  reassigned_at?: string | null
  reassigned_to_profile_id?: string | null
  reassigned_to_name?: string | null
  reassignment_reason?: ReassignmentReason | null
  reassignment_notes?: string | null

  created_at?: string | null
  updated_at?: string | null
}

// =============================================================================
// REQUEST TYPES
// =============================================================================

/**
 * POST /assignments/manual - give a service request to an agent of the scope
 */
export interface ManualAssignmentRequest {
  item_id: string
  item_type?: 'service_request'
  agent_profile_id: string
  /** 1 (lowest) to 10 (highest); the default priority when omitted */
  priority_level?: number
  /** At most 500 characters */
  notes?: string
}

/**
 * POST /assignments/auto - dispatch a service request (entity rules, then
 * scoring). The backend derives the entity and the site from the request.
 */
export interface AutoAssignmentRequest {
  item_id: string
  item_type?: 'service_request'
}

/**
 * PUT /assignments/{id}/reassign - returns the NEW open assignment
 */
export interface ReassignmentRequest {
  new_agent_profile_id: string
  reason: ReassignmentReason
  /** At most 500 characters */
  notes?: string
}

/**
 * PATCH /assignments/{id}/priority - integer 1-10
 */
export interface UpdatePriorityRequest {
  priority_level: PriorityLevel
}

/**
 * PATCH /assignments/{id}/deadline - 1 to 90 days, from the current deadline
 * (or from now when the assignment had none)
 */
export interface ExtendDeadlineRequest {
  additional_days: number
}

/**
 * PATCH /assignments/{id}/notes - at most 5000 characters
 */
export interface UpdateNotesRequest {
  notes: string
}

/**
 * GET /assignments/{id}/eligible-agents - agents the assignment can be
 * reassigned to (same competence rule as PUT /{id}/reassign)
 */
export interface EligibleAgent {
  agent_profile_id: string
  full_name: string
  email: string | null
  entity_code: string | null
  current_assignments: number
  max_concurrent_assignments: number
  capacity_percent: number
  workload_status: string
  availability: string
  is_recommended: boolean
}

// =============================================================================
// FILTER TYPES
// =============================================================================

/**
 * Filters of GET /assignments (the only query parameters the backend reads).
 * `status` is sent as `status_filter`; `limit` is capped at 200.
 */
export interface AssignmentFilters {
  agent_profile_id?: string
  status?: AssignmentStatus
  item_id?: string
  item_type?: string
  limit?: number
  offset?: number
}
