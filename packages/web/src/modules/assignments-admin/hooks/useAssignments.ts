/**
 * Assignments Hooks
 * React Query hooks for the admin assignment pages
 *
 * @module assignments-admin/hooks
 *
 * BACKEND ALIGNMENT:
 * Routes: /api/v1/assignments (app/modules/assignment/api/assignment_routes.py)
 */

'use client'

import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { assignmentsApi } from '../services/api'
import type {
  AutoAssignmentRequest,
  ReassignmentRequest,
  UpdatePriorityRequest,
  ExtendDeadlineRequest,
  UpdateNotesRequest,
  AssignmentFilters,
} from '../types'

// =============================================================================
// QUERY KEYS
// =============================================================================

export const assignmentsKeys = {
  all: ['assignments'] as const,
  lists: () => [...assignmentsKeys.all, 'list'] as const,
  list: (filters: AssignmentFilters) => [...assignmentsKeys.lists(), filters] as const,
  details: () => [...assignmentsKeys.all, 'detail'] as const,
  detail: (id: string) => [...assignmentsKeys.details(), id] as const,
  eligibleAgents: (id: string) => [...assignmentsKeys.detail(id), 'eligible-agents'] as const,
}

// =============================================================================
// QUERY HOOKS
// =============================================================================

/** GET /assignments/ */
export function useAssignments(filters?: AssignmentFilters) {
  return useQuery({
    queryKey: assignmentsKeys.list(filters || {}),
    queryFn: () => assignmentsApi.getAll(filters),
  })
}

/** GET /assignments/{id} */
export function useAssignment(id: string) {
  return useQuery({
    queryKey: assignmentsKeys.detail(id),
    queryFn: () => assignmentsApi.getById(id),
    enabled: !!id,
  })
}

/** GET /assignments/{id}/eligible-agents (only while the assignment is open) */
export function useEligibleAgents(id: string, enabled = true) {
  return useQuery({
    queryKey: assignmentsKeys.eligibleAgents(id),
    queryFn: () => assignmentsApi.getEligibleAgents(id),
    enabled: !!id && enabled,
  })
}

// =============================================================================
// MUTATIONS
// =============================================================================

/**
 * POST /assignments/auto - requires assignment.auto_assign.
 * Rejects with a 409 when no agent is available or the service request is
 * not waiting for an agent.
 */
export function useAutoAssignment() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (data: AutoAssignmentRequest) => assignmentsApi.createAuto(data),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.lists() })
    },
  })
}

/**
 * PUT /assignments/{id}/reassign - requires assignment.reassign.
 * Resolves with the NEW open assignment (the old one is closed as reassigned).
 */
export function useReassignAssignment() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: ReassignmentRequest }) =>
      assignmentsApi.reassign(id, data),
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.lists() })
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.detail(variables.id) })
    },
  })
}

/**
 * DELETE /assignments/{id} - requires assignment.cancel.
 * The service request goes back to automatic dispatch.
 */
export function useCancelAssignment() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (id: string) => assignmentsApi.cancel(id),
    onSuccess: (_, id) => {
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.lists() })
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.detail(id) })
    },
  })
}

/** PATCH /assignments/{id}/priority - requires assignment.update_priority */
export function useUpdateAssignmentPriority() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: UpdatePriorityRequest }) =>
      assignmentsApi.updatePriority(id, data),
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.lists() })
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.detail(variables.id) })
    },
  })
}

/** PATCH /assignments/{id}/deadline - requires assignment.extend_deadline */
export function useExtendAssignmentDeadline() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: ExtendDeadlineRequest }) =>
      assignmentsApi.extendDeadline(id, data),
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.lists() })
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.detail(variables.id) })
    },
  })
}

/** PATCH /assignments/{id}/notes - requires assignment.update_notes */
export function useUpdateAssignmentNotes() {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: ({ id, data }: { id: string; data: UpdateNotesRequest }) =>
      assignmentsApi.updateNotes(id, data),
    onSuccess: (_, variables) => {
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.lists() })
      queryClient.invalidateQueries({ queryKey: assignmentsKeys.detail(variables.id) })
    },
  })
}
