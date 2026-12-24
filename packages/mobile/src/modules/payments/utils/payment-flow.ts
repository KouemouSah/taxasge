/**
 * Pure logic of the F6b payment routing journey (mobile) — shared by the
 * wizard, the retry sheet, the licence bundle and the licence plan panel.
 *
 * Backend contract: `payments/models/routing.py` (providers, instructions),
 * `service_requests/models/service_request.py::PaymentStatusResponse`
 * (last_payment_status, gateway_flow, expires_at).
 */
import {
  PAYMENT_ROUTING_ERROR_CODES,
  TERMINAL_PAYMENT_STATUSES,
  type GatewayFlow,
  type PaymentInstructions,
  type PaymentProviderOption,
  type PaymentRoutingErrorCode,
  type PaymentStatus,
  type RoutedPaymentMethod,
} from '../types/payments.types';

/** Flows where the payer completes the payment outside the app, then waits. */
export type AwaitingFlow = Exclude<GatewayFlow, 'redirect'>;

// ---------------------------------------------------------------------------
// Method selection
// ---------------------------------------------------------------------------

/** Provider chosen in the wallet chooser (undefined when not found). */
export function selectedProvider(
  method: RoutedPaymentMethod | undefined,
  providerCode: string | null | undefined,
): PaymentProviderOption | undefined {
  if (!method || !providerCode) return undefined;
  return method.providers?.find((p) => p.code === providerCode);
}

/** A wallet must be picked before paying. */
export function needsProviderChoice(method: RoutedPaymentMethod | undefined): boolean {
  return !!method?.requires_provider_choice && (method.providers?.length ?? 0) > 1;
}

/**
 * The phone is asked only when the serving wallet pushes an approval request:
 * the chosen provider when there is a choice, else the method-level flag
 * (`requires_phone` = one of its providers uses push_request).
 */
export function phoneRequiredFor(
  method: RoutedPaymentMethod | undefined,
  providerCode: string | null | undefined,
): boolean {
  if (!method) return false;
  if (needsProviderChoice(method)) {
    return selectedProvider(method, providerCode)?.flow === 'push_request';
  }
  return method.requires_phone;
}

/** `provider_code` to send, only when the payer had to choose. */
export function providerCodeToSend(
  method: RoutedPaymentMethod | undefined,
  providerCode: string | null | undefined,
): string | undefined {
  if (!needsProviderChoice(method)) return undefined;
  return selectedProvider(method, providerCode)?.code;
}

/** Wallet picked when required (a stale code of another method does not count). */
export function providerChoiceComplete(
  method: RoutedPaymentMethod | undefined,
  providerCode: string | null | undefined,
): boolean {
  return !needsProviderChoice(method) || !!selectedProvider(method, providerCode);
}

// ---------------------------------------------------------------------------
// After initiation
// ---------------------------------------------------------------------------

export interface InitiationOutcomeInput {
  success?: boolean;
  redirect_url?: string | null;
  action_type?: string | null;
  expires_at?: string | null;
  instructions?: PaymentInstructions | null;
}

export type NextPaymentStep =
  | { kind: 'redirect'; url: string }
  | {
      kind: 'await';
      flow: AwaitingFlow;
      expiresAt: string | null;
      instructions: PaymentInstructions | null;
    }
  | { kind: 'none' };

/**
 * What the app does once the backend accepted the initiation:
 * open the checkout page, show the waiting screen, or nothing (cash/check).
 */
export function nextStepAfterInitiation(result: InitiationOutcomeInput): NextPaymentStep {
  if (result.success === false) return { kind: 'none' };
  const action = result.action_type ?? null;
  const flow = result.instructions?.flow;
  if (action === 'wait_confirmation' || flow === 'push_request') {
    return {
      kind: 'await',
      flow: 'push_request',
      expiresAt: result.expires_at ?? null,
      instructions: result.instructions ?? null,
    };
  }
  if (action === 'payer_instructions' || flow === 'payer_initiated') {
    return {
      kind: 'await',
      flow: 'payer_initiated',
      expiresAt: result.expires_at ?? null,
      instructions: result.instructions ?? null,
    };
  }
  if (result.redirect_url) return { kind: 'redirect', url: result.redirect_url };
  return { kind: 'none' };
}

/**
 * Route params of `/wizard/payment-result`: non-sensitive hints only.
 * Merchant code / reference / USSD are NEVER passed (nor read) as params —
 * a crafted deep link could display an attacker's merchant code (phishing):
 * the screen reads them from the status poll `instructions` (server-side).
 * Never the phone number either, only the backend mask (display-only).
 */
export interface AwaitingRouteParams {
  service_request_id: string;
  flow: AwaitingFlow;
  expires_at?: string;
  /** Already masked by the backend (`+240*****1234`). */
  phone_masked?: string;
  session_id?: string;
  payment_id?: string;
}

export function awaitingRouteParams(
  serviceRequestId: string,
  step: Extract<NextPaymentStep, { kind: 'await' }>,
  extra: { sessionId?: string; paymentId?: string | null } = {},
): AwaitingRouteParams {
  const i = step.instructions;
  const params: AwaitingRouteParams = { service_request_id: serviceRequestId, flow: step.flow };
  const set = <K extends keyof AwaitingRouteParams>(k: K, v: string | null | undefined) => {
    if (v) params[k] = v as AwaitingRouteParams[K];
  };
  set('expires_at', step.expiresAt);
  set('phone_masked', i?.payer_phone_masked);
  set('session_id', extra.sessionId);
  set('payment_id', extra.paymentId);
  return params;
}

export function paymentResultHref(params: AwaitingRouteParams): string {
  const qs = new URLSearchParams();
  (Object.keys(params) as (keyof AwaitingRouteParams)[]).forEach((k) => {
    const v = params[k];
    if (v) qs.set(k, v);
  });
  return `/wizard/payment-result?${qs.toString()}`;
}

/** Backend mask `+240*****1234` (route params are user input: anything else is dropped). */
export function parsePhoneMask(raw: string | null | undefined): string | null {
  return raw && /^\+240\*{3,}\d{4}$/.test(raw) ? raw : null;
}

/** ISO date param, dropped when not a date. */
export function parseIsoParam(raw: string | null | undefined): string | null {
  return raw && !Number.isNaN(Date.parse(raw)) ? raw : null;
}

/** Reads the `flow` route param defensively (deep links are user input). */
export function parseAwaitingFlow(raw: string | null | undefined): AwaitingFlow | null {
  return raw === 'push_request' || raw === 'payer_initiated' ? raw : null;
}

// ---------------------------------------------------------------------------
// Waiting screen: countdown + state
// ---------------------------------------------------------------------------

/** Seconds left before `expiresAt` (negative once past), null when unknown. */
export function secondsLeft(expiresAt: string | null | undefined, nowMs: number): number | null {
  if (!expiresAt) return null;
  const t = Date.parse(expiresAt);
  if (Number.isNaN(t)) return null;
  return Math.ceil((t - nowMs) / 1000);
}

/** `m:ss` (or `h:mm:ss` beyond one hour); never negative. */
export function formatCountdown(seconds: number): string {
  const s = Math.max(0, Math.floor(seconds));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const ss = String(s % 60).padStart(2, '0');
  return h > 0 ? `${h}:${String(m).padStart(2, '0')}:${ss}` : `${m}:${ss}`;
}

/**
 * After the deadline the server cancels the request on its next (throttled)
 * provider check: keep polling this long to read that verdict.
 */
export const EXPIRY_GRACE_SECONDS = 45;
/** Polling never runs longer than this, whatever the deadline. */
export const MAX_AWAITING_POLL_SECONDS = 30 * 60;
const DEFAULT_AWAITING_POLL_SECONDS = 5 * 60;

/** Number of status polls to allow for a waiting screen. */
export function awaitingMaxAttempts(
  expiresAt: string | null | undefined,
  nowMs: number,
  intervalMs: number,
): number {
  const left = secondsLeft(expiresAt, nowMs);
  const window = left == null
    ? DEFAULT_AWAITING_POLL_SECONDS
    : Math.min(Math.max(left, 0) + EXPIRY_GRACE_SECONDS, MAX_AWAITING_POLL_SECONDS);
  return Math.max(1, Math.ceil((window * 1000) / intervalMs));
}

export type AwaitingPhase = 'loading' | 'waiting' | 'completed' | 'failed' | 'expired' | 'timeout';

export interface AwaitingStatusInput {
  status?: PaymentStatus | string | null;
  paid?: boolean;
  last_payment_status?: PaymentStatus | string | null;
}

/**
 * State of the waiting screen. Only the SERVER declares an expiry
 * (`last_payment_status === 'cancelled'`): past the local deadline without a
 * verdict the screen shows `timeout` ("still checking"), never "expired" — a
 * late provider confirmation must not lead the payer to pay twice.
 */
export function awaitingPhase(
  data: AwaitingStatusInput | null | undefined,
  opts: { pollingExhausted: boolean; secondsLeft: number | null },
): AwaitingPhase {
  if (data) {
    const last = data.last_payment_status ?? null;
    if (data.paid || data.status === 'completed' || data.status === 'refunded' || last === 'completed') {
      return 'completed';
    }
    if (last === 'cancelled') return 'expired';
    if (last === 'failed') return 'failed';
    if (!last) {
      if (data.status === 'failed') return 'failed';
      if (data.status === 'cancelled') return 'expired';
    }
  }
  if (opts.pollingExhausted) return 'timeout';
  if (opts.secondsLeft != null && opts.secondsLeft < -EXPIRY_GRACE_SECONDS) return 'timeout';
  return data ? 'waiting' : 'loading';
}

/** Polling stops once the latest payment (or the request) reached a verdict. */
export function isAwaitingSettled(data: AwaitingStatusInput | null | undefined): boolean {
  if (!data) return false;
  if (!data.last_payment_status) {
    return !!data.paid || TERMINAL_PAYMENT_STATUSES.has(data.status as PaymentStatus);
  }
  const phase = awaitingPhase(data, { pollingExhausted: false, secondsLeft: null });
  return phase === 'completed' || phase === 'failed' || phase === 'expired';
}

// ---------------------------------------------------------------------------
// Errors
// ---------------------------------------------------------------------------

export function isRoutingErrorCode(code: unknown): code is PaymentRoutingErrorCode {
  return typeof code === 'string'
    && (PAYMENT_ROUTING_ERROR_CODES as readonly string[]).includes(code);
}

/**
 * Routing error code carried by a failed initiation, whatever the entry point:
 * `{success:false, error}` body, or an HTTP error whose detail is
 * `{code}` (bundle/licence) / `{code:'PAYMENT_FAILED', details:{payment_error}}` (wizard).
 */
export function paymentRoutingErrorCode(errOrResult: unknown): PaymentRoutingErrorCode | null {
  const found = paymentErrorCandidates(errOrResult).find(isRoutingErrorCode);
  return found ?? null;
}

/** Every place a failed initiation may carry an error code. */
function paymentErrorCandidates(errOrResult: unknown): unknown[] {
  const candidates: unknown[] = [];
  const asObj = errOrResult as Record<string, unknown> | null | undefined;
  if (asObj && typeof asObj === 'object') {
    candidates.push(asObj.error, asObj.error_code);
    const data = (asObj.response as { data?: unknown } | undefined)?.data as
      | Record<string, unknown>
      | undefined;
    const detail = (data?.detail ?? data) as Record<string, unknown> | undefined;
    if (detail && typeof detail === 'object') {
      candidates.push(detail.code, detail.error);
      const details = detail.details as Record<string, unknown> | undefined;
      if (details && typeof details === 'object') candidates.push(details.payment_error);
    }
  }
  return candidates;
}

/**
 * Wizard payment refused because the session state changed under the client
 * (backend `_revalidate_for_payment` / payment lock, HTTP 409 or 422).
 * Refresh codes: the amount or the checks were recomputed server-side, so a
 * fresh quote must be fetched and shown. Busy codes: a payment is running.
 */
export const WIZARD_QUOTE_REFRESH_CODES = [
  'TARIFF_CHANGED',
  'NOT_READY_FOR_PAYMENT',
  'VALIDATION_ERRORS',
] as const;
export const WIZARD_PAYMENT_BUSY_CODES = ['SESSION_LOCKED', 'PAYMENT_IN_PROGRESS'] as const;
export type WizardPaymentConflictCode =
  | (typeof WIZARD_QUOTE_REFRESH_CODES)[number]
  | (typeof WIZARD_PAYMENT_BUSY_CODES)[number];

const WIZARD_CONFLICT_CODES: readonly string[] = [
  ...WIZARD_QUOTE_REFRESH_CODES,
  ...WIZARD_PAYMENT_BUSY_CODES,
];

export function wizardPaymentConflictCode(errOrResult: unknown): WizardPaymentConflictCode | null {
  const found = paymentErrorCandidates(errOrResult).find(
    (c): c is WizardPaymentConflictCode =>
      typeof c === 'string' && WIZARD_CONFLICT_CODES.includes(c),
  );
  return found ?? null;
}

export function needsQuoteRefresh(code: WizardPaymentConflictCode): boolean {
  return (WIZARD_QUOTE_REFRESH_CODES as readonly string[]).includes(code);
}

/** i18n key of a wizard payment conflict (`payments.wizardConflict.<CODE>`). */
export function wizardConflictKey(code: WizardPaymentConflictCode): string {
  return `payments.wizardConflict.${code}`;
}

/** i18n key of a routing error (`payments.routingError.<CODE>`). */
export function routingErrorKey(code: PaymentRoutingErrorCode): string {
  return `payments.routingError.${code}`;
}
