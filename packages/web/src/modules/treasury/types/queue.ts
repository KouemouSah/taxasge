/**
 * Counter queue (phase D) — shared queue of the collecting entity, filtered
 * by treasury counter (site). A payment is taken with a renewable lease
 * ("claim") before it can be validated or rejected.
 *
 * BACKEND: /api/v1/admin/service-requests/treasury/queue/*
 */

/** `mine` = the agent's own counter, `all` = every site of the entity, or a site UUID. */
export type QueueSite = 'mine' | 'all' | string;

export type QueueMethod = 'cash' | 'check';

export interface QueueItem {
  paymentId: string;
  paymentReference: string;
  amount: number;
  currency: string;
  paymentMethod: string;
  workflowStatus: string;
  createdAt: string;
  slaTargetDate: string | null;
  payerName: string | null;
  serviceReference: string | null;
  workflowCode: string | null;
  batchReference: string | null;
  treasuryLocationId: string | null;
  treasuryLocationName: string | null;
  claimedByMe: boolean;
  claimedByOther: boolean;
  claimExpiresAt: string | null;
}

export interface QueueCounts {
  /** Pending payments at the selected counter. */
  site: number;
  /** Pending payments across the collecting entity. */
  entity: number;
  /** Payments currently held (claimed) by the caller. */
  mine: number;
}

export interface QueuePage {
  items: QueueItem[];
  nextCursor: string | null;
  counts: QueueCounts;
  /** Sum over the whole site queue (server-side), not just this page. */
  siteAmount: number;
}

export interface QueueParams {
  site?: QueueSite;
  method?: QueueMethod;
  cursor?: string | null;
  limit?: number;
}

export interface ClaimResult {
  paymentId: string;
  claimExpiresAt: string;
}

export interface ReleaseResult {
  paymentId: string;
  released: boolean;
}
