/**
 * Agent workload form (admin agents/[id]/workload): schema and the mapping
 * between the saved workload and the form.
 */
import { z } from 'zod';
import { AgentAvailability, type AgentWorkload } from '@/modules/agents-admin/types';

// =============================================================================
// VALIDATION SCHEMA
// =============================================================================

export const workloadSchema = z.object({
  max_concurrent_assignments: z.coerce.number().int().min(1).max(100),
  availability: z.nativeEnum(AgentAvailability),
  availability_reason: z.string().optional(),
  unavailable_until: z.string().optional(),
  active_specializations: z.string().optional(), // comma-separated
  preferred_declaration_types: z.string().optional(), // comma-separated
});

export type WorkloadFormData = z.infer<typeof workloadSchema>;

/** Form values of a saved workload (the date input takes YYYY-MM-DD). */
export function workloadToForm(workload: AgentWorkload | undefined): WorkloadFormData {
  return {
    max_concurrent_assignments: workload?.max_concurrent_assignments || 10,
    availability: (workload?.availability as AgentAvailability) || AgentAvailability.AVAILABLE,
    availability_reason: workload?.availability_reason || '',
    unavailable_until: workload?.unavailable_until ? workload.unavailable_until.slice(0, 10) : '',
    active_specializations: workload?.active_specializations?.join(', ') || '',
    preferred_declaration_types: workload?.preferred_declaration_types?.join(', ') || '',
  };
}

/** Comma-separated input to a list; an emptied field clears the list ([] is sent, not "no change"). */
export function splitList(value: string | undefined): string[] {
  return (value ?? '').split(',').map((s) => s.trim()).filter(Boolean);
}

