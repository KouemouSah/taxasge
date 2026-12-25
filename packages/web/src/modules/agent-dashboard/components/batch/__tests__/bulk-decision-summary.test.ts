import { describe, expect, it } from '@jest/globals';

import {
  BATCH_DONE_STATUSES,
  BATCH_PENDING_STATUSES,
  summarizeBulkDecision,
} from '../bulk-decision-summary';

const error = (code?: string) => ({ item_id: 'i', beneficiary: 'b', code, error: 'refused' });

describe('summarizeBulkDecision', () => {
  it('reports a full success', () => {
    expect(
      summarizeBulkDecision({ processed: 3, failed: 0, errors: [], batch_completed: true }),
    ).toEqual({ processed: 3, failed: 0, notAssigned: 0 });
  });

  it('separates requests held by another agent from real failures', () => {
    expect(
      summarizeBulkDecision({
        processed: 2,
        failed: 3,
        errors: [error('not_assigned'), error('not_assigned'), error('status_changed')],
        batch_completed: false,
      }),
    ).toEqual({ processed: 2, failed: 1, notAssigned: 2 });
  });

  it('keeps a failure without a code as a failure', () => {
    expect(
      summarizeBulkDecision({ processed: 0, failed: 1, errors: [error()], batch_completed: false }),
    ).toEqual({ processed: 0, failed: 1, notAssigned: 0 });
  });
});

describe('batch statuses', () => {
  it('counts only real review statuses as pending', () => {
    expect([...BATCH_PENDING_STATUSES]).toEqual(['SUBMITTED', 'UNDER_REVIEW']);
  });

  it('matches the statuses the backend treats as finalized', () => {
    expect([...BATCH_DONE_STATUSES]).toEqual(['DOSSIER_VALIDE', 'REJECTED', 'COMPLETED', 'EXPIRED']);
  });
});
