import type { BulkDecisionResult } from '../../services/agent-requests-api'

/** Request statuses still under review (the bulk decision acts on these). */
export const BATCH_PENDING_STATUSES: readonly string[] = ['SUBMITTED', 'UNDER_REVIEW']

/** Request statuses a batch counts as finalized (batch_repository.check_and_complete_batch). */
export const BATCH_DONE_STATUSES: readonly string[] = ['DOSSIER_VALIDE', 'REJECTED', 'COMPLETED', 'EXPIRED']

export interface BulkDecisionSummary {
  processed: number
  /** Real failures (status changed meanwhile, escalated, ...). */
  failed: number
  /** Requests held by another agent: not an error of this agent, shown apart. */
  notAssigned: number
}

export function summarizeBulkDecision(result: BulkDecisionResult): BulkDecisionSummary {
  const notAssigned = result.errors.filter((e) => e.code === 'not_assigned').length
  return {
    processed: result.processed,
    failed: Math.max(result.failed - notAssigned, 0),
    notAssigned,
  }
}
