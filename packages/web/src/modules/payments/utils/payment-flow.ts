/**
 * Wallet payment flow helpers (phase F6b) — pure, shared by every payment
 * entry point and by the waiting screen
 * (app/[locale]/(dashboard)/dashboard/service-requests/[id]/payment/result).
 *
 * Security: the waiting-screen URL carries only a non-sensitive flow hint
 * and an allow-listed "Try again" path. Payment instructions (merchant code,
 * reference, USSD) are NEVER read from the URL — a crafted link would show an
 * attacker's merchant code on our domain; the screen renders them only from
 * the status poll (server-side instructions). The masked payer phone
 * (display-only) is handed over through sessionStorage, keyed by request id.
 */

import type {
  LastPaymentStatus,
  PaymentFlow,
  PaymentInstructions,
  PaymentProviderOption,
} from '../types/routing'
import { isWalletActionType } from '../types/routing'
import { isValidGqPhone } from './gq-phone'

// ----------------------------------------------------------------- selection

/** The subset of a method's info the wallet/phone fields need. */
export interface ElectronicMethodInfo {
  providers?: PaymentProviderOption[]
  requiresProviderChoice?: boolean
  requiresPhone?: boolean
}

/** provider_code to send: only when the payer had to choose a wallet. */
export function providerCodeToSend(
  method: ElectronicMethodInfo | null | undefined,
  selectedProvider: string | null,
): string | undefined {
  if (!method?.requiresProviderChoice || !selectedProvider) return undefined
  return method.providers?.some((p) => p.code === selectedProvider) ? selectedProvider : undefined
}

/** Phone to send: only when a serving provider pushes an approval request. */
export function phoneToSend(
  method: ElectronicMethodInfo | null | undefined,
  phone: string,
): string | undefined {
  if (!method?.requiresPhone) return undefined
  const trimmed = phone.trim()
  return trimmed ? trimmed : undefined
}

/** Can the payer submit this method with the current wallet / phone input? */
export function canSubmitElectronic(
  method: ElectronicMethodInfo | null | undefined,
  selectedProvider: string | null,
  phone: string,
): boolean {
  if (!method) return false
  if (method.requiresProviderChoice && !providerCodeToSend(method, selectedProvider)) return false
  if (method.requiresPhone && !isValidGqPhone(phone)) return false
  return true
}

// ------------------------------------------------------------- waiting screen

const LOCALES = ['es', 'fr', 'en'] as const
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const SAFE_SEGMENT = '[A-Za-z0-9-]{1,64}'
/** Internal pages the "Try again" button may return to (never an open redirect). */
const SAFE_BACK_RE = new RegExp(
  `^/(${LOCALES.join('|')})/dashboard/` +
    `(service-requests/${SAFE_SEGMENT}(/wizard)?|empresas/${SAFE_SEGMENT}|` +
    `bundle-payment/${SAFE_SEGMENT}|batch-requests/${SAFE_SEGMENT})$`,
)
/** Masked phone as the API formats it: "+240*****1234". */
const MASKED_PHONE_RE = /^\+240\*{5}\d{4}$/
const WALLET_FLOWS: ReadonlyArray<PaymentFlow> = ['push_request', 'payer_initiated']

export const WAIT_STORAGE_PREFIX = 'payment-wait:'

export interface WalletInitiation {
  actionType?: string | null
  instructions?: PaymentInstructions | null
}

/** The only parameters the waiting screen reads from its URL (no instruction value). */
export interface WaitParams {
  /** Display hint until the first status poll answers */
  flow: Extract<PaymentFlow, 'push_request' | 'payer_initiated'>
  backPath: string | null
}

export function safeBackPath(value: string | null | undefined): string | null {
  return value && SAFE_BACK_RE.test(value) ? value : null
}

/**
 * URL of the waiting screen for a wallet initiation, or null when the action
 * is not a wallet flow (redirect / manual) or the request id is not a UUID.
 */
export function buildWaitUrl(params: {
  locale: string
  requestId: string | null | undefined
  initiation: WalletInitiation
  backPath?: string | null
}): string | null {
  const { locale, requestId, initiation, backPath } = params
  if (!requestId || !UUID_RE.test(requestId)) return null
  if (!isWalletActionType(initiation.actionType)) return null
  const flow: WaitParams['flow'] =
    initiation.actionType === 'wait_confirmation' ? 'push_request' : 'payer_initiated'
  const q = new URLSearchParams({ flow })
  const back = safeBackPath(backPath)
  if (back) q.set('back', back)
  const lang = (LOCALES as readonly string[]).includes(locale) ? locale : 'es'
  return `/${lang}/dashboard/service-requests/${requestId}/payment/result?${q.toString()}`
}

/**
 * Waiting-screen parameters, or null for a plain bank-redirect return.
 * Any instruction-like parameter (merchant, ref, ussd, expires…) is ignored.
 */
export function parseWaitParams(search: Pick<URLSearchParams, 'get'>): WaitParams | null {
  const flow = search.get('flow')
  if (!flow || !(WALLET_FLOWS as readonly string[]).includes(flow)) return null
  return {
    flow: flow as WaitParams['flow'],
    backPath: safeBackPath(search.get('back')),
  }
}

/** Instructions to display: from the server only, and only for a wallet flow that has some. */
export function displayableInstructions(
  instructions: PaymentInstructions | null | undefined,
): PaymentInstructions | null {
  if (!instructions || instructions.flow !== 'payer_initiated') return null
  if (!instructions.merchantCode && !instructions.paymentReference && !instructions.ussdCode) return null
  return instructions
}

/** Masked payer phone handed to the waiting screen (never the full number). */
export function storeMaskedPhone(requestId: string, masked: string | null | undefined): void {
  if (typeof window === 'undefined' || !masked || !MASKED_PHONE_RE.test(masked)) return
  try {
    window.sessionStorage.setItem(`${WAIT_STORAGE_PREFIX}${requestId}`, masked)
  } catch {
    /* storage disabled: the screen shows the generic sentence */
  }
}

export function readMaskedPhone(requestId: string): string | null {
  if (typeof window === 'undefined') return null
  try {
    const v = window.sessionStorage.getItem(`${WAIT_STORAGE_PREFIX}${requestId}`)
    return v && MASKED_PHONE_RE.test(v) ? v : null
  } catch {
    return null
  }
}

/**
 * Hand-over to the waiting screen after a wallet initiation: stores the
 * masked phone and returns the URL to navigate to (null = not a wallet flow).
 */
export function walletWaitUrl(params: {
  locale: string
  requestId: string | null | undefined
  initiation: WalletInitiation
  backPath?: string | null
}): string | null {
  const url = buildWaitUrl(params)
  if (url && params.requestId) storeMaskedPhone(params.requestId, params.initiation.instructions?.payerPhoneMasked)
  return url
}

// -------------------------------------------------------------------- polling

export const EXPIRY_GRACE_MS = 15_000
/** Poll cadence: fast while the payer is likely acting, then backed off. */
export const POLL_FAST_MS = 3_000
export const POLL_SLOW_MS = 10_000
export const POLL_FAST_ATTEMPTS = 20
/**
 * Absolute ceiling of one waiting screen, whatever the server deadline: past
 * it the screen shows the neutral "still being verified" state (the webhook
 * settles the payment; the citizen can re-check later).
 */
export const MAX_WAIT_MS = 30 * 60_000

/** Delay before poll number `attempt + 1` (attempt = polls already made). */
export function pollDelayMs(attempt: number): number {
  return attempt < POLL_FAST_ATTEMPTS ? POLL_FAST_MS : POLL_SLOW_MS
}

export type PollOutcome ='success' | 'failed' | 'expired' | 'continue' | 'timeout'

export interface PollStatus {
  paid: boolean
  status: string
  lastPaymentStatus?: LastPaymentStatus | string | null
  expiresAt?: string | null
}

/**
 * Decide what the waiting screen does after one status poll.
 *
 * - completed → success; failed → failed;
 * - cancelled latest payment → expired (the server cancels an expired phone
 *   request) — "try again";
 * - otherwise keep polling while the phone request is within its deadline;
 *   past `maxAttempts` with no live deadline → timeout ("still processing").
 */
export function pollOutcome(
  s: PollStatus,
  ctx: { attempt: number; maxAttempts: number; now: number; expiresAt: string | null; startedAt?: number },
): PollOutcome {
  if (s.paid || s.status === 'completed' || s.lastPaymentStatus === 'completed') return 'success'
  if (s.status === 'failed' || s.lastPaymentStatus === 'failed') return 'failed'
  if (s.lastPaymentStatus === 'cancelled') return 'expired'
  if (ctx.startedAt !== undefined && ctx.now - ctx.startedAt >= MAX_WAIT_MS) return 'timeout'
  const deadline = Date.parse(s.expiresAt || ctx.expiresAt || '')
  // Past the deadline, a short grace lets the server cancel the request
  // (its provider re-check is throttled to one call every 10 s).
  if (!Number.isNaN(deadline) && ctx.now < deadline + EXPIRY_GRACE_MS) return 'continue'
  return ctx.attempt >= ctx.maxAttempts ? 'timeout' : 'continue'
}

/** Whole seconds left before `expiresAt` (0 once passed, null when unknown). */
export function secondsLeft(expiresAt: string | null | undefined, now: number): number | null {
  if (!expiresAt) return null
  const t = Date.parse(expiresAt)
  if (Number.isNaN(t)) return null
  return Math.max(0, Math.ceil((t - now) / 1000))
}

/** "m:ss" countdown label. */
export function formatCountdown(seconds: number): string {
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return `${m}:${String(s).padStart(2, '0')}`
}
