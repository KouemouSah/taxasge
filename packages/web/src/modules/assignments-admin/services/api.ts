/**
 * Assignments Admin API Service
 *
 * @module assignments-admin/services
 *
 * BACKEND ALIGNMENT:
 * Routes: /api/v1/assignments (app/modules/assignment/api/assignment_routes.py)
 * Models: app/modules/assignment/models/assignment_history.py
 *
 * Endpoints:
 * - GET    /assignments/                → list_assignments (agent: own, supervisor: scope)
 * - GET    /assignments/{id}            → get_assignment
 * - POST   /assignments/manual          → create_manual_assignment
 * - POST   /assignments/auto            → create_auto_assignment (409: no agent / not waiting)
 * - PUT    /assignments/{id}/reassign   → reassign_assignment (returns the NEW assignment)
 * - DELETE /assignments/{id}            → cancel_assignment (request back to dispatch)
 * - PATCH  /assignments/{id}/priority   → update_priority  (open assignments only, else 409)
 * - PATCH  /assignments/{id}/deadline   → extend_deadline  (open assignments only, else 409)
 * - PATCH  /assignments/{id}/notes      → update_notes     (open assignments only, else 409)
 *
 * Uses the axios client so callers can read the HTTP status of a failure
 * (core/api/errors.getApiErrorInfo), e.g. the 409 of the auto dispatch.
 */

import apiClient from '@/core/api/client'
import type {
  Assignment,
  ManualAssignmentRequest,
  AutoAssignmentRequest,
  ReassignmentRequest,
  UpdatePriorityRequest,
  ExtendDeadlineRequest,
  UpdateNotesRequest,
  AssignmentFilters,
  EligibleAgent,
} from '../types'

const ASSIGNMENTS_BASE = '/assignments'

/** Backend cap of GET /assignments `limit` */
export const ASSIGNMENTS_MAX_LIMIT = 200

export const assignmentsApi = {
  /**
   * GET /assignments/ - only the query parameters the backend reads.
   * Trailing slash avoids FastAPI's 307 redirect.
   */
  getAll: async (filters?: AssignmentFilters): Promise<Assignment[]> => {
    const res = await apiClient.get<Assignment[]>(`${ASSIGNMENTS_BASE}/`, {
      params: {
        agent_profile_id: filters?.agent_profile_id,
        status_filter: filters?.status,
        item_id: filters?.item_id,
        item_type: filters?.item_type,
        limit: Math.min(filters?.limit ?? ASSIGNMENTS_MAX_LIMIT, ASSIGNMENTS_MAX_LIMIT),
        offset: filters?.offset ?? 0,
      },
    })
    return res.data
  },

  /** GET /assignments/{id} */
  getById: async (id: string): Promise<Assignment> => {
    const res = await apiClient.get<Assignment>(`${ASSIGNMENTS_BASE}/${id}`)
    return res.data
  },

  /** POST /assignments/manual - requires assignment.create */
  createManual: async (data: ManualAssignmentRequest): Promise<Assignment> => {
    const res = await apiClient.post<Assignment>(`${ASSIGNMENTS_BASE}/manual`, {
      item_id: data.item_id,
      item_type: data.item_type ?? 'service_request',
      agent_profile_id: data.agent_profile_id,
      priority_level: data.priority_level,
      notes: data.notes,
    })
    return res.data
  },

  /**
   * POST /assignments/auto - requires assignment.auto_assign.
   * The dispatcher derives the entity and the site from the service request.
   */
  createAuto: async (data: AutoAssignmentRequest): Promise<Assignment> => {
    const res = await apiClient.post<Assignment>(`${ASSIGNMENTS_BASE}/auto`, {
      item_id: data.item_id,
      item_type: data.item_type ?? 'service_request',
    })
    return res.data
  },

  /** GET /assignments/{id}/eligible-agents - competent targets, best first */
  getEligibleAgents: async (id: string): Promise<EligibleAgent[]> => {
    const res = await apiClient.get<EligibleAgent[]>(`${ASSIGNMENTS_BASE}/${id}/eligible-agents`)
    return res.data
  },

  /** PUT /assignments/{id}/reassign - returns the NEW open assignment */
  reassign: async (id: string, data: ReassignmentRequest): Promise<Assignment> => {
    const res = await apiClient.put<Assignment>(`${ASSIGNMENTS_BASE}/${id}/reassign`, {
      new_agent_profile_id: data.new_agent_profile_id,
      reason: data.reason,
      notes: data.notes,
    })
    return res.data
  },

  /** DELETE /assignments/{id} - the service request goes back to automatic dispatch */
  cancel: async (id: string): Promise<void> => {
    await apiClient.delete(`${ASSIGNMENTS_BASE}/${id}`)
  },

  /** PATCH /assignments/{id}/priority - integer 1-10 */
  updatePriority: async (id: string, data: UpdatePriorityRequest): Promise<Assignment> => {
    const res = await apiClient.patch<Assignment>(`${ASSIGNMENTS_BASE}/${id}/priority`, {
      priority_level: data.priority_level,
    })
    return res.data
  },

  /** PATCH /assignments/{id}/deadline - 1 to 90 additional days */
  extendDeadline: async (id: string, data: ExtendDeadlineRequest): Promise<Assignment> => {
    const res = await apiClient.patch<Assignment>(`${ASSIGNMENTS_BASE}/${id}/deadline`, {
      additional_days: data.additional_days,
    })
    return res.data
  },

  /** PATCH /assignments/{id}/notes - at most 5000 characters */
  updateNotes: async (id: string, data: UpdateNotesRequest): Promise<Assignment> => {
    const res = await apiClient.patch<Assignment>(`${ASSIGNMENTS_BASE}/${id}/notes`, {
      notes: data.notes,
    })
    return res.data
  },
}
