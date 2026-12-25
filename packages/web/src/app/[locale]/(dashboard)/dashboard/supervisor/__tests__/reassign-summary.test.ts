import { describe, expect, it } from '@jest/globals';

import { summarizeBulkReassign } from '../reassign-summary';

describe('summarizeBulkReassign', () => {
  it('reports a full success', () => {
    expect(summarizeBulkReassign({ reassigned: 3, failed: 0 })).toEqual({
      kind: 'success',
      key: 'team.reassignSuccess',
      values: { count: 3 },
    });
  });

  it('warns when some assignments were refused', () => {
    expect(summarizeBulkReassign({ reassigned: 2, failed: 1 })).toEqual({
      kind: 'warning',
      key: 'team.reassignPartial',
      values: { reassigned: 2, failed: 1 },
    });
  });

  it('warns when nothing could be reassigned', () => {
    expect(summarizeBulkReassign({ reassigned: 0, failed: 4 }).kind).toBe('warning');
  });
});
