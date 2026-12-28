/**
 * Assignments Admin Module
 * Assignment management for administrators and supervisors
 *
 * @module assignments-admin
 *
 * BACKEND ALIGNMENT:
 * Routes: /api/v1/assignments (app/modules/assignment/api/assignment_routes.py)
 * Models: app/modules/assignment/models/assignment_history.py
 */

// Hooks
export * from './hooks'

// Types
export type {
  AssignmentStatus,
  AssignmentMethod,
  ItemType,
  ReassignmentReason,
  PriorityLevel,
  Assignment,
  ManualAssignmentRequest,
  AutoAssignmentRequest,
  ReassignmentRequest,
  UpdatePriorityRequest,
  ExtendDeadlineRequest,
  UpdateNotesRequest,
  AssignmentFilters,
  EligibleAgent,
} from './types'
export { OPEN_ASSIGNMENT_STATUSES, isOpenAssignment } from './types'

// Services
export { assignmentsApi, ASSIGNMENTS_MAX_LIMIT } from './services/api'
