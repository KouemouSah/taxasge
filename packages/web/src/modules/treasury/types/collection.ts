/**
 * Collection accounts, routing, payment providers and the gateway review
 * queue (phases F1, F2, F6). Mirrors:
 *  - packages/backend/app/modules/payments/api/collection_routes.py
 *  - packages/backend/app/modules/webhooks/api/webhook_routes.py (review)
 */

export type BankCode = 'BANGE' | 'CCEIBANK' | 'SGBGE' | 'ECOBANK' | 'BGFI';
export type CollectionChannel = 'counter' | 'bank_transfer' | 'electronic';
export type CollectionMode = 'treasury_collects' | 'entity_collects';

export interface EntityBankAccount {
  id: string;
  entity_code: string;
  entity_name?: string;
  bank_code: BankCode;
  label: string;
  /** Always masked by the API ("•••• 1234"); MOCK-… placeholders as is. */
  account_number_masked: string;
  iban_masked: string | null;
  currency: 'XAF';
  accepts_collection: boolean;
  accepts_reversement: boolean;
  is_primary_collection: boolean;
  is_primary_reversement: boolean;
  is_mock: boolean;
  is_active: boolean;
  notes: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface CollectionRoutingRow {
  entity_code: string;
  channel: CollectionChannel;
  mode: CollectionMode;
  updated_at: string;
  updated_by_name: string | null;
}

export interface EntityCoverage {
  entity_code: string;
  entity_name: string;
  is_collector: boolean;
  active_accounts: number;
  real_accounts: number;
  has_collection_account: boolean;
  has_reversement_account: boolean;
  only_mock: boolean;
  missing_real_account: boolean;
}

export interface CollectionOverview {
  environment_is_production: boolean;
  default_collector: string;
  accounts: EntityBankAccount[];
  routing: CollectionRoutingRow[];
  coverage: EntityCoverage[];
  channels: CollectionChannel[];
  banks: BankCode[];
}

export interface AccountCreateInput {
  entity_code: string;
  bank_code: BankCode;
  label: string;
  account_number: string;
  iban?: string | null;
  accepts_collection: boolean;
  accepts_reversement: boolean;
  is_primary_collection: boolean;
  is_primary_reversement: boolean;
  is_active: boolean;
  notes?: string | null;
}

export type AccountUpdateInput = Partial<
  Pick<
    AccountCreateInput,
    | 'label'
    | 'iban'
    | 'accepts_collection'
    | 'accepts_reversement'
    | 'is_primary_collection'
    | 'is_primary_reversement'
    | 'is_active'
    | 'notes'
  >
>;

export interface RoutingInput {
  entity_code: string;
  channel: CollectionChannel;
  mode: CollectionMode;
}

export type SpecStatus = 'assumed' | 'partial' | 'documented' | 'verified' | 'awaiting_participant_spec';

export interface PaymentProviderStatus {
  code: string;
  name: string;
  profile_valid: boolean;
  profile_error: string | null;
  integration: 'legacy_gateway' | 'config_driven' | 'simulator' | null;
  spec_status: SpecStatus | null;
  spec_note: string | null;
  environment: string;
  enabled_environments: string[];
  enabled_here: boolean;
  /** role -> secret present (never the value) */
  secrets: Record<string, boolean>;
  gateway_registered: boolean;
  webhook_configured: boolean;
  capabilities: Partial<Record<'initiate' | 'status' | 'refund' | 'split' | 'qr', boolean>>;
  ready: boolean;
  updated_at: string | null;
}

/** Electronic methods routed to providers (payment_method_routes, F6b). */
export type ElectronicPaymentMethod = 'mobile_money' | 'card' | 'bank_transfer';
export type ProviderFlow = 'redirect' | 'push_request' | 'payer_initiated';

/** GET /treasury/collection/method-routes → routes[] */
export interface PaymentMethodRoute {
  payment_method: ElectronicPaymentMethod;
  provider_code: string;
  provider_name: string;
  /** 1 = tried first */
  priority: number;
  is_active: boolean;
  /** null when the provider profile is invalid */
  flow: ProviderFlow | null;
  /** active AND provider ready here: only ready routes reach citizens */
  ready: boolean;
}

/** PUT /treasury/collection/method-routes (treasury.manage_settings) */
export interface PaymentMethodRouteInput {
  payment_method: ElectronicPaymentMethod;
  provider_code: string;
  /** 1..999 */
  priority: number;
  is_active: boolean;
}

export type ReviewReason =
  | 'amount_mismatch'
  | 'currency_mismatch'
  | 'non_integer_amount'
  | 'amount_missing'
  | 'late_payment'
  | 'unmatched'
  | 'duplicate_payment';

export type ReviewResolution = 'apply' | 'refund_required' | 'link';

export interface GatewayReviewItem {
  id: string;
  provider: string;
  provider_reference: string;
  event_status: string;
  source: string;
  merchant_reference: string | null;
  amount: number | null;
  currency: string | null;
  review_reason: ReviewReason | string;
  detail: string | null;
  resolution: ReviewResolution | null;
  resolution_note: string | null;
  resolved_at: string | null;
  created_at: string;
  bank_transaction_id: string | null;
  payment_id: string | null;
  payment_reference: string | null;
  expected_amount: number | null;
  expected_currency: string | null;
  payment_status: string | null;
  fee_type: string | null;
  payer_name: string | null;
  resolved_by_name: string | null;
}

export interface GatewayReviewPage {
  items: GatewayReviewItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface ReviewResolveInput {
  resolution: ReviewResolution;
  note: string;
  payment_id?: string;
}
