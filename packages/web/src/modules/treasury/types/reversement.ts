/**
 * Reversements (phase F3): transfers, by the collector (TESORO), of the
 * shares it collected for entities with their own budget. Mirrors:
 *  - packages/backend/app/modules/payments/api/reversement_routes.py
 *  - packages/backend/app/modules/payments/services/reversement_service.py
 */

export type ReversementStatus = 'draft' | 'submitted' | 'approved' | 'executed' | 'confirmed' | 'cancelled';
export type ReversementOrigin = 'manual' | 'auto';
export type ReversementPolicy = 'transfer' | 'state_budget';

/** Actions the API allows the signed-in user on one batch (detail.permissions). */
export type ReversementAction =
  | 'refresh'
  | 'submit'
  | 'approve'
  | 'return'
  | 'execute'
  | 'cancel'
  | 'confirm'
  | 'transfer_order';

/** GET /treasury/reversements/pending → items[] (one per debtor/beneficiary pair) */
export interface ReversementPendingItem {
  debtor_entity_code: string;
  beneficiary_entity_code: string;
  beneficiary_name: string;
  shares: number;
  owed: number;
  reversals: number;
  /** negative or 0: transferred shares whose payment was reversed since */
  reversal_amount: number;
  net: number;
  oldest_held_at: string | null;
  live_batches: number;
  live_amount: number;
  has_account: boolean;
}

export interface ReversementPending {
  items: ReversementPendingItem[];
  total_net: number;
  can_prepare: boolean;
  can_approve: boolean;
}

export interface ReversementBatchSummary {
  id: string;
  reference: string;
  debtor_entity_code: string;
  beneficiary_entity_code: string;
  beneficiary_name: string;
  period_start: string;
  period_end: string;
  origin: ReversementOrigin;
  status: ReversementStatus;
  currency: string;
  total_amount: number;
  lines_count: number;
  transfer_reference: string | null;
  value_date: string | null;
  created_at: string;
  submitted_at: string | null;
  approved_at: string | null;
  executed_at: string | null;
  confirmed_at: string | null;
  cancelled_at: string | null;
  /** approved for longer than the execution SLA */
  overdue: boolean;
}

export interface ReversementBatchPage {
  total: number;
  items: ReversementBatchSummary[];
}

export interface ReversementLine {
  id: string;
  share_kind: string;
  line_type: 'share' | 'reversal';
  amount: number;
  held_at: string | null;
  payment_reference: string | null;
  payment_method: string | null;
  receipt_number: string | null;
  request_reference: string | null;
  workflow_code: string | null;
}

export interface ReversementEvent {
  action: string;
  from_status: ReversementStatus | null;
  to_status: ReversementStatus | null;
  details: Record<string, unknown>;
  created_at: string;
  actor_name: string | null;
}

export interface ReversementBatchDetail extends ReversementBatchSummary {
  debtor_name: string;
  notes: string | null;
  destination_bank: string | null;
  destination_label: string | null;
  destination_account_masked: string | null;
  destination_is_mock: boolean | null;
  source_bank: string | null;
  source_account_masked: string | null;
  created_by_name: string | null;
  submitted_by_name: string | null;
  approved_by_name: string | null;
  executed_by_name: string | null;
  confirmed_by_name: string | null;
  cancelled_by_name: string | null;
  has_proof: boolean;
  /** first page of the lines (100 max); see lines_total and GET .../lines */
  lines: ReversementLine[];
  lines_total: number;
  events: ReversementEvent[];
  /** lines whose share changed since the batch was built (live batches only) */
  stale_lines: number;
  permissions: ReversementAction[];
}

export interface ReversementCreateInput {
  debtor_entity_code: string;
  beneficiary_entity_code: string;
  period_start: string;
  period_end: string;
  notes?: string | null;
}

export interface ReversementCreateResult {
  id: string;
  reference: string;
  status: 'draft';
  total_amount: number;
  lines_count: number;
  shares: number;
  reversals: number;
}

export interface ReversementExecuteInput {
  transfer_reference: string;
  /** YYYY-MM-DD */
  value_date: string;
  source_account_id?: string | null;
  proof: File;
}

export interface ReversementSourceAccount {
  id: string;
  bank_code: string;
  label: string;
  account_number_masked: string;
  is_mock: boolean;
}

export interface ReversementPolicyRow {
  entity_code: string;
  name: string;
  entity_type: string;
  parent_code: string | null;
  /** null = inherited from the parent (or State budget by default) */
  own_policy: ReversementPolicy | null;
  effective_policy: ReversementPolicy;
  effective_from: string | null;
  notes: string | null;
  updated_at: string | null;
  updated_by_name: string | null;
  has_account: boolean;
}

export interface ReversementPolicyInput {
  policy: ReversementPolicy | null;
  notes?: string | null;
}

export type ReversementDocument = 'transfer-order' | 'statement-pdf' | 'statement-xlsx';

/** GET /treasury/reversements/batches/{id}/lines?limit=&offset= (limit ≤ 500) */
export interface ReversementLinePage {
  total: number;
  items: ReversementLine[];
}

/** GET /treasury/reversements/summary (scoped like /batches) */
export interface ReversementSummary {
  by_status: Record<ReversementStatus, { count: number; amount: number }>;
  overdue: number;
}

export interface ReversementBatchFilters {
  status: ReversementStatus | null;
  beneficiary: string | null;
  /** literal search on the batch or transfer reference (60 chars max) */
  q: string;
}
