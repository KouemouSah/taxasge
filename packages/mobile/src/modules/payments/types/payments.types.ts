/**
 * Payment types — aligned with backend Pydantic models in
 * `packages/backend/app/modules/payments/models/payment.py` and
 * `packages/backend/app/modules/service_requests/models/service_request.py:626`
 * (PaymentStatusResponse).
 */

/** Matches `payment_status_enum` in DB + `PaymentStatus` in Pydantic. */
export type PaymentStatus =
  | 'pending'
  | 'processing'
  | 'completed'
  | 'failed'
  | 'cancelled'
  | 'refunded';

/**
 * Mirrors backend Pydantic `PaymentMethod` (payment.py:33-39).
 * Note: `bange_wallet` was dropped by migration 167 ("dead column, never used")
 * and is intentionally absent here despite still appearing as a display label
 * in `treasury_export_service.py`. Do NOT add it back without re-introducing
 * the enum value in Pydantic first.
 */
export type PaymentMethod =
  | 'mobile_money'
  | 'card'
  | 'bank_transfer'
  | 'cash'
  | 'check';

/** Matches `payment_type_enum` in DB + `PaymentType` in Pydantic. */
export type PaymentType = 'full' | 'partial' | 'installment' | 'complementary';

/** A single payment record. Mirrors `PaymentResponse` (payment.py:97-119). */
export interface Payment {
  id: string;
  user_id: string;
  tax_declaration_id: string | null;
  fiscal_service_id: number | null;
  payment_plan_id: string | null;
  installment_id: string | null;
  base_amount: number;
  penalties: number;
  interest: number;
  /** Total = base + penalties + interest. */
  amount: number;
  currency: string;
  payment_type: PaymentType;
  payment_method: PaymentMethod;
  bank_reference: string | null;
  bank_transaction_id: string | null;
  status: PaymentStatus;
  idempotency_key: string;
  created_at: string;
  updated_at: string;
  paid_at: string | null;
  declaration_type?: string | null;
  fiscal_service_name?: string | null;
  user_email?: string | null;
}

/** Mirrors `PaymentListResponse` (payment.py:121). */
export interface PaymentListResponse {
  payments: Payment[];
  total: number;
  page: number;
  page_size: number;
}

/**
 * Response of `GET /service-requests/{request_id}/payment/status`.
 * Mirrors `PaymentStatusResponse` (service_request.py:626).
 *
 * Note: `payment_method` is sourced from `service_requests.form_data.payment_method`
 * which is a free-form string the backend does not validate against the
 * `PaymentMethod` enum (`routes.py:1249`). We therefore type it as a raw string
 * and let the UI fall back gracefully when an unknown value comes through.
 */
export interface PaymentStatusPolled {
  status: PaymentStatus;
  paid: boolean;
  payment_id: string | null;
  amount: number | null;
  currency: string;
  payment_method: string | null;
  completed_at: string | null;
  /**
   * F6b — status of the latest electronic payment of the request, re-checked
   * with its provider on each poll (throttled server-side). `cancelled` means
   * the phone approval request expired: the payer must try again.
   */
  last_payment_status?: PaymentStatus | null;
  gateway_flow?: GatewayFlow | null;
  /** ISO — deadline of the open approval request / payment. */
  expires_at?: string | null;
  /**
   * F6b — payer instructions rebuilt SERVER-SIDE (payment row + provider
   * profile) while the latest payment is pending/processing; the ONLY source
   * of merchant code / reference / USSD on the waiting screen (never route
   * params: a crafted deep link must not display another merchant code).
   * `payer_phone_masked` is null here.
   */
  instructions?: PaymentInstructions | null;
}

export interface PaymentsListFilters {
  page: number;
  page_size: number;
  status?: PaymentStatus;
}

/** Statuses considered terminal — polling stops as soon as one is reached. */
export const TERMINAL_PAYMENT_STATUSES: ReadonlySet<PaymentStatus> = new Set([
  'completed',
  'failed',
  'cancelled',
  'refunded',
]);

// ---------------------------------------------------------------------------
// Provider routing (phase F6b) — backend `payments/models/routing.py`
// ---------------------------------------------------------------------------

/**
 * How the payer completes an electronic payment:
 * - `redirect`: checkout page (bank / BANGE) opened in the browser;
 * - `push_request`: the wallet pushes an approval request to the phone;
 * - `payer_initiated`: the payer pays from the wallet with merchant code + reference.
 */
export type GatewayFlow = 'redirect' | 'push_request' | 'payer_initiated';

/** Mirrors `PaymentProviderOption` — a ready provider serving a method. */
export interface PaymentProviderOption {
  code: string;
  name: string;
  flow: GatewayFlow;
  push_timeout_seconds: number | null;
}

/** Mirrors `PaymentInstructions` — next step when there is no checkout page. */
export interface PaymentInstructions {
  flow: GatewayFlow;
  payment_reference: string | null;
  payer_phone_masked: string | null;
  merchant_code: string | null;
  ussd_code: string | null;
}

/**
 * `action_type` of the initiation responses. `wait_confirmation` and
 * `payer_instructions` carry NO redirect_url (F6b).
 */
export type PaymentActionType =
  | 'redirect'
  | 'wait_confirmation'
  | 'payer_instructions'
  | 'agent_validation'
  | 'agent_validation_cash'
  | 'agent_validation_check';

/** Routing refusals the payer can act on (translated client-side by code). */
export const PAYMENT_ROUTING_ERROR_CODES = [
  'METHOD_NOT_AVAILABLE',
  'PROVIDER_REQUIRED',
  'PROVIDER_NOT_AVAILABLE',
  'PHONE_INVALID',
] as const;
export type PaymentRoutingErrorCode = (typeof PAYMENT_ROUTING_ERROR_CODES)[number];

/** The method fields the wallet chooser / phone rule depend on. */
export interface RoutedPaymentMethod {
  /** True when at least one serving provider pushes an approval request. */
  requires_phone: boolean;
  /** Ready providers serving this method (empty for cash/check). */
  providers?: PaymentProviderOption[];
  /** Several wallets: the payer must pick one and send `provider_code`. */
  requires_provider_choice?: boolean;
}

// ---------------------------------------------------------------------------
// Retry payment (POST /service-requests/{id}/payment/initiate)
// ---------------------------------------------------------------------------

/**
 * Mirrors backend `PaymentMethodInfo` (routes.py:1294). One entry per active
 * payment processor in the backend registry.
 */
export interface RequestPaymentMethodInfo extends RoutedPaymentMethod {
  code: PaymentMethod;
  label_es: string;
  label_en: string;
  label_fr: string;
  processor_type: string;
  requires_phone: boolean;
  requires_redirect: boolean;
  requires_agent_validation: boolean;
}

/** Mirrors backend `PaymentMethodsResponse` (routes.py:1311). */
export interface RequestPaymentMethodsResponse {
  methods: RequestPaymentMethodInfo[];
  default_method: PaymentMethod | null;
}

/**
 * Body of `POST /service-requests/{id}/payment/initiate`. Mirrors backend
 * `PaymentInitiateRequest`. `phone_number` is required for `mobile_money`,
 * `return_url` is for BANGE redirect callbacks.
 */
export interface RetryPaymentRequest {
  payment_method: PaymentMethod;
  phone_number?: string;
  return_url?: string;
  /** Wallet chosen when `requires_provider_choice` (F6b). */
  provider_code?: string;
}

/**
 * Response of `POST /service-requests/{id}/payment/initiate`. Mirrors backend
 * `PaymentInitiateResponse`. `action_type` drives the next
 * step: `redirect` (open redirect_url), `wait_confirmation` /
 * `payer_instructions` (F6b, no redirect — see `instructions`),
 * `agent_validation` for cash/check.
 */
export interface RetryPaymentResponse {
  success: boolean;
  payment_id?: string | null;
  payment_reference?: string | null;
  payment_status?: PaymentStatus | null;
  redirect_url?: string | null;
  action_type?: PaymentActionType | string | null;
  requires_action?: boolean;
  message_es?: string | null;
  message_fr?: string | null;
  message_en?: string | null;
  /** ISO — deadline of the payment / phone approval request. */
  expires_at?: string | null;
  /** Routing / gateway error code when `success` is false. */
  error?: string | null;
  /** F6b — set for `wait_confirmation` / `payer_instructions`. */
  instructions?: PaymentInstructions | null;
}
