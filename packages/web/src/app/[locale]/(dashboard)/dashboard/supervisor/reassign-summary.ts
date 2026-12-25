/**
 * Outcome of POST /supervisor/bulk/reassign for the toast.
 *
 * The backend moves each assignment in its own transition: one decided or
 * escalated meanwhile is refused without blocking the others, so a partial
 * result must not be reported as a full success.
 */
export interface BulkReassignResult {
  reassigned: number;
  failed: number;
}

export type ReassignSummary =
  | { kind: 'success'; key: 'team.reassignSuccess'; values: { count: number } }
  | { kind: 'warning'; key: 'team.reassignPartial'; values: { reassigned: number; failed: number } };

export function summarizeBulkReassign(result: BulkReassignResult): ReassignSummary {
  if (result.failed > 0) {
    return {
      kind: 'warning',
      key: 'team.reassignPartial',
      values: { reassigned: result.reassigned, failed: result.failed },
    };
  }
  return { kind: 'success', key: 'team.reassignSuccess', values: { count: result.reassigned } };
}
