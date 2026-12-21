/**
 * Batch payment waiting logic (phase F3) — pure, shared by the batch detail
 * panel and its tests. Reuses the single-payment polling contract
 * (modules/payments/utils/payment-flow.ts): 3 s × 20 then 10 s, stop
 * 15 s after the server deadline, absolute cap 30 min.
 */

import { pollOutcome, type PollOutcome } from '@/modules/payments/utils/payment-flow'
import { BatchStatus, type BatchPaymentStatus } from '../types'

export interface BatchPollContext {
  /** Polls already made, this one included */
  attempt: number
  now: number
  startedAt: number
  /** Last server deadline seen (kept when a later poll omits it) */
  expiresAt: string | null
}

/**
 * What the batch waiting panel does after one GET .../payment-status.
 *
 * - batch PAYMENT_FAILED → `expired` (cancelled / expired request) or
 *   `failed` — both offer "pay again";
 * - paid (PAID / IN_PROGRESS / COMPLETED, or nothing to pay) → `success`;
 * - with a server deadline (phone approval): keep polling until
 *   deadline + 15 s, then `timeout` ("still being verified");
 * - without deadline (bank checkout): keep polling up to the 30-min cap.
 */
export function batchPollOutcome(s: BatchPaymentStatus, ctx: BatchPollContext): PollOutcome {
  if (s.batchStatus === BatchStatus.PAYMENT_FAILED) {
    return s.lastPaymentStatus === 'cancelled' ? 'expired' : 'failed'
  }
  const deadline = Date.parse(s.expiresAt || ctx.expiresAt || '')
  return pollOutcome(
    {
      paid: s.paid,
      status: s.status,
      lastPaymentStatus: s.lastPaymentStatus,
      expiresAt: s.expiresAt,
    },
    {
      attempt: ctx.attempt,
      // A running deadline decides alone; otherwise only the 30-min cap stops
      maxAttempts: Number.isNaN(deadline) ? Number.POSITIVE_INFINITY : 0,
      now: ctx.now,
      expiresAt: ctx.expiresAt,
      startedAt: ctx.startedAt,
    },
  )
}
