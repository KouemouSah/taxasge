/**
 * Agent workload form: the saved workload is what the form opens with (it
 * used to open with defaults and overwrite the agent's settings on save),
 * and an emptied list clears it.
 */
import { describe, it, expect } from '@jest/globals';
import { AgentAvailability, type AgentWorkload } from '@/modules/agents-admin/types';
import { splitList, workloadSchema, workloadToForm } from '../workload-form';

const saved = {
  max_concurrent_assignments: 25,
  availability: AgentAvailability.ON_LEAVE,
  availability_reason: 'Congé annuel',
  unavailable_until: '2027-01-15T00:00:00+00:00',
  active_specializations: ['PASAPORTE_NUEVO', 'DNI_NUEVO'],
  preferred_declaration_types: [],
} as unknown as AgentWorkload;

describe('workloadToForm', () => {
  it('maps the saved workload, date cut to the date input format', () => {
    expect(workloadToForm(saved)).toEqual({
      max_concurrent_assignments: 25,
      availability: AgentAvailability.ON_LEAVE,
      availability_reason: 'Congé annuel',
      unavailable_until: '2027-01-15',
      active_specializations: 'PASAPORTE_NUEVO, DNI_NUEVO',
      preferred_declaration_types: '',
    });
  });

  it('falls back to defaults only while nothing is loaded', () => {
    expect(workloadToForm(undefined)).toMatchObject({
      max_concurrent_assignments: 10, availability: AgentAvailability.AVAILABLE, unavailable_until: '',
    });
  });

  it('round-trips through the schema', () => {
    expect(workloadSchema.safeParse(workloadToForm(saved)).success).toBe(true);
  });
});

describe('splitList', () => {
  it('trims, drops blanks, and an emptied field gives [] (clears the list)', () => {
    expect(splitList(' A, ,B ,')).toEqual(['A', 'B']);
    expect(splitList('')).toEqual([]);
    expect(splitList(undefined)).toEqual([]);
  });
});
