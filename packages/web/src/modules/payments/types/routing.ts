/**
 * Citizen payment routing contract (phase F6b).
 *
 * Mirrors packages/backend/app/modules/payments/models/routing.py, shared by
 * every payment entry point (service request, wizard, licence, bundle, batch):
 * which wallets/providers serve a method and what the payer does after
 * initiation when there is no checkout page.
 */

export type PaymentFlow = 'redirect' | 'push_request' | 'payer_initiated'

/** A ready provider serving a method (the payer may have to choose). */
export interface PaymentProviderOption {
  code: string
  name: string
  flow: PaymentFlow
  pushTimeoutSeconds: number | null
}

/** Next step when there is no checkout page (phone approval / merchant code). */
export interface PaymentInstructions {
  flow: PaymentFlow
  paymentReference: string | null
  payerPhoneMasked: string | null
  merchantCode: string | null
  ussdCode: string | null
}

export interface BackendPaymentProviderOption {
  code: string
  name: string
  flow: PaymentFlow
  push_timeout_seconds?: number | null
}

export interface BackendPaymentInstructions {
  flow: PaymentFlow
  payment_reference?: string | null
  payer_phone_masked?: string | null
  merchant_code?: string | null
  ussd_code?: string | null
}

/**
 * `action_type` values of an initiation. `redirect` opens the checkout page;
 * the two wallet flows have no redirect_url and lead to the waiting screen.
 */
export const WALLET_ACTION_TYPES = ['wait_confirmation', 'payer_instructions'] as const
export type WalletActionType = (typeof WALLET_ACTION_TYPES)[number]

export function isWalletActionType(value: string | null | undefined): value is WalletActionType {
  return !!value && (WALLET_ACTION_TYPES as readonly string[]).includes(value)
}

/** Routing refusals the payer can act on (translated under paymentFlow.errors). */
export const ROUTING_ERROR_CODES = [
  'METHOD_NOT_AVAILABLE',
  'PROVIDER_REQUIRED',
  'PROVIDER_NOT_AVAILABLE',
  'PHONE_INVALID',
] as const
export type RoutingErrorCode = (typeof ROUTING_ERROR_CODES)[number]

export function isRoutingErrorCode(value: unknown): value is RoutingErrorCode {
  return typeof value === 'string' && (ROUTING_ERROR_CODES as readonly string[]).includes(value)
}

/**
 * Wizard payment refused because the server re-computed the amount or re-ran
 * the blocking checks on the session (backend `_revalidate_for_payment`).
 * The client must fetch a fresh quote and show it — never retry blindly.
 */
export const QUOTE_CONFLICT_CODES = [
  'TARIFF_CHANGED',
  'NOT_READY_FOR_PAYMENT',
  'VALIDATION_ERRORS',
] as const
export type QuoteConflictCode = (typeof QUOTE_CONFLICT_CODES)[number]

export function isQuoteConflictCode(value: unknown): value is QuoteConflictCode {
  return typeof value === 'string' && (QUOTE_CONFLICT_CODES as readonly string[]).includes(value)
}

/** A persist / payment is already running for this wizard session. */
export const PAYMENT_BUSY_CODES = ['SESSION_LOCKED', 'PAYMENT_IN_PROGRESS'] as const
export type PaymentBusyCode = (typeof PAYMENT_BUSY_CODES)[number]

export function isPaymentBusyCode(value: unknown): value is PaymentBusyCode {
  return typeof value === 'string' && (PAYMENT_BUSY_CODES as readonly string[]).includes(value)
}

/** Status of the latest electronic payment (GET .../payment/status). */
export type LastPaymentStatus = 'pending' | 'processing' | 'completed' | 'failed' | 'cancelled'

export function transformProviderOption(p: BackendPaymentProviderOption): PaymentProviderOption {
  return {
    code: p.code,
    name: p.name,
    flow: p.flow,
    pushTimeoutSeconds: p.push_timeout_seconds ?? null,
  }
}

export function transformInstructions(
  i: BackendPaymentInstructions | null | undefined,
): PaymentInstructions | null {
  if (!i) return null
  return {
    flow: i.flow,
    paymentReference: i.payment_reference ?? null,
    payerPhoneMasked: i.payer_phone_masked ?? null,
    merchantCode: i.merchant_code ?? null,
    ussdCode: i.ussd_code ?? null,
  }
}

/**
 * A method a citizen may use (camelCase of the backend method_info dict):
 * manual methods + electronic methods with at least one READY provider.
 * Served by GET /service-requests/{id}/payment/methods, the wizard
 * prepare-payment and GET /licenses/{id}/payment-options (payment_methods).
 */
export interface CitizenPaymentMethod {
  code: string
  labelEs: string
  labelFr: string
  labelEn: string
  processorType: string
  /** True only when a serving provider pushes an approval request to the phone */
  requiresPhone: boolean
  requiresRedirect: boolean
  requiresAgentValidation: boolean
  providers: PaymentProviderOption[]
  /** Several wallets: the payer must choose one and send provider_code */
  requiresProviderChoice: boolean
}

/** Backend method_info dict (snake_case). */
export interface BackendCitizenPaymentMethod {
  code: string
  label_es: string
  label_fr: string
  label_en: string
  processor_type: string
  requires_phone: boolean
  requires_redirect: boolean
  requires_agent_validation: boolean
  providers?: BackendPaymentProviderOption[]
  requires_provider_choice?: boolean
}

export function transformCitizenMethod(m: BackendCitizenPaymentMethod): CitizenPaymentMethod {
  return {
    code: m.code,
    labelEs: m.label_es,
    labelFr: m.label_fr,
    labelEn: m.label_en,
    processorType: m.processor_type,
    requiresPhone: !!m.requires_phone,
    requiresRedirect: !!m.requires_redirect,
    requiresAgentValidation: !!m.requires_agent_validation,
    providers: (m.providers ?? []).map(transformProviderOption),
    requiresProviderChoice: !!m.requires_provider_choice,
  }
}

/** Defensive list transform: a missing / malformed list offers nothing. */
export function transformCitizenMethods(list: unknown): CitizenPaymentMethod[] {
  if (!Array.isArray(list)) return []
  return list
    .filter((m): m is BackendCitizenPaymentMethod => !!m && typeof m === 'object' && typeof (m as { code?: unknown }).code === 'string')
    .map(transformCitizenMethod)
}

/** Label of a method in the UI language (backend labels). */
export function citizenMethodLabel(m: Pick<CitizenPaymentMethod, 'labelEs' | 'labelFr' | 'labelEn' | 'code'>, locale: string): string {
  return (locale === 'fr' ? m.labelFr : locale === 'en' ? m.labelEn : m.labelEs) || m.code
}
