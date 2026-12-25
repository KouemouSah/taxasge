import { describe, expect, it } from '@jest/globals';

import {
  canHandleEscalation,
  pruneEscalationSelection,
  selectableEscalationIds,
} from '../escalation-four-eyes';
import type { Escalation } from '../types';

const row = (queue_id: string, escalated_by_me?: boolean): Escalation => ({
  id: queue_id,
  queue_id,
  reason: 'unclear photo',
  priority_score: 40,
  status: 'UNDER_REVIEW',
  escalation_status: 'pending',
  case_reference: `SR-${queue_id}`,
  case_type: 'PASAPORTE_NUEVO',
  escalated_by_name: 'Ana',
  escalated_by_email: '',
  escalated_at: '2026-12-25T10:00:00Z',
  created_at: '2026-12-25T09:00:00Z',
  escalated_by_me,
});

describe('four-eyes on escalations', () => {
  it('lets the supervisor handle escalations raised by someone else', () => {
    expect(canHandleEscalation(row('a'))).toBe(true);
    expect(canHandleEscalation(row('a', false))).toBe(true);
  });

  it('refuses the caller own escalation and an empty selection', () => {
    expect(canHandleEscalation(row('a', true))).toBe(false);
    expect(canHandleEscalation(null)).toBe(false);
  });

  it('never offers the caller own escalations for a bulk action', () => {
    expect(selectableEscalationIds([row('a'), row('b', true), row('c')])).toEqual(['a', 'c']);
    expect(selectableEscalationIds(undefined)).toEqual([]);
  });

  it('drops selected ids that are gone or became the caller own escalation', () => {
    const kept = pruneEscalationSelection(new Set(['a', 'b', 'gone']), [row('a'), row('b', true)]);
    expect(Array.from(kept)).toEqual(['a']);
  });
});
