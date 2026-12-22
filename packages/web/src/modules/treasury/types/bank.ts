/**
 * Bank deposits of counted cash and bank statement reconciliation (phase F4).
 * Mirrors (to_public: UUID → string, Decimal → number, dates → ISO string):
 *  - packages/backend/app/modules/payments/api/bank_routes.py
 *  - packages/backend/app/modules/payments/services/deposit_service.py
 *  - packages/backend/app/modules/payments/services/bank_reconciliation_service.py
 */

import type { CashKind } from './cash';

// ================================================================ deposits

export type DepositStatus = 'prepared' | 'in_transit' | 'confirmed' | 'discrepancy' | 'cancelled';

/** Actions the API allows the signed-in user on one deposit (detail.permissions). */
export type DepositAction = 'send' | 'cancel' | 'confirm_manual' | 'resolve' | 'slip_pdf';

export type ConfirmationMode = 'statement' | 'manual';

/** GET /treasury/bank/deposits/summary (scoped to the user's entity unless treasury). */
export interface DepositSummary {
  by_status: Record<DepositStatus, { count: number; amount: number }>;
  /** booked sessions not yet in a live deposit */
  to_deposit: { sessions: number; amount: number };
}

/** GET /treasury/bank/deposits/eligible-sessions → items[] */
export interface EligibleSession {
  id: string;
  session_number: string;
  entity_code: string;
  kind: CashKind;
  business_date: string;
  booked_at: string | null;
  /** booked without a real count (amount = ledger net) */
  is_historical: boolean;
  counted: boolean;
  agent_name: string | null;
  amount: number;
}

/** GET /treasury/bank/deposits/carriers?entity= → items[] (active agents of the entity) */
export interface DepositCarrier {
  id: string;
  full_name: string | null;
}

/** GET /treasury/bank/deposits/accounts?entity= → items[] */
export interface DepositAccount {
  id: string;
  entity_code: string;
  bank_code: string;
  label: string;
  account_masked: string | null;
  is_mock: boolean;
  is_primary_collection: boolean;
  /** false: MOCK account in production (refused by the API) */
  usable: boolean;
}

export interface DepositListItem {
  id: string;
  reference: string;
  entity_code: string;
  entity_name: string;
  status: DepositStatus;
  currency: string;
  expected_amount: number;
  confirmed_amount: number | null;
  sessions_count: number;
  slip_number: string | null;
  slip_date: string | null;
  prepared_at: string;
  sent_at: string | null;
  confirmed_at: string | null;
  confirmation_mode: ConfirmationMode | null;
  bank_code: string | null;
  account_is_mock: boolean | null;
}

export interface DepositPage {
  total: number;
  items: DepositListItem[];
}

export interface DepositSession {
  id: string;
  session_number: string;
  kind: CashKind;
  business_date: string;
  booked_at: string | null;
  is_historical: boolean;
  amount: number;
  agent_name: string | null;
}

export interface DepositEvent {
  action: string;
  from_status: DepositStatus | null;
  to_status: DepositStatus | null;
  details: Record<string, unknown>;
  created_at: string;
  actor_name: string | null;
}

export interface DepositStatementLine {
  id: string;
  value_date: string;
  amount: number;
  bank_reference: string | null;
  description: string | null;
}

/** GET /treasury/bank/deposits/{id} */
export interface DepositDetail extends DepositListItem {
  destination_account_id: string;
  account_label: string | null;
  account_masked: string | null;
  carried_by: string | null;
  prepared_by: string;
  sent_by: string | null;
  confirmed_by: string | null;
  resolved_by: string | null;
  cancelled_by: string | null;
  resolved_at: string | null;
  cancelled_at: string | null;
  statement_line_id: string | null;
  confirmation_note: string | null;
  resolution_note: string | null;
  cancel_reason: string | null;
  notes: string | null;
  created_at: string;
  updated_at: string;
  prepared_by_name: string | null;
  carried_by_name: string | null;
  sent_by_name: string | null;
  confirmed_by_name: string | null;
  resolved_by_name: string | null;
  cancelled_by_name: string | null;
  has_slip: boolean;
  sessions: DepositSession[];
  events: DepositEvent[];
  statement_line: DepositStatementLine | null;
  permissions: DepositAction[];
}

export interface DepositFilters {
  status: DepositStatus | null;
  /** literal search on the deposit reference or slip number (60 chars max) */
  q: string;
}

export interface DepositCreateInput {
  session_ids: string[];
  destination_account_id: string;
  carried_by?: string | null;
  notes?: string | null;
}

export interface DepositCreateResult {
  id: string;
  reference: string;
  status: 'prepared';
  expected_amount: number;
  sessions_count: number;
}

export interface DepositSendInput {
  slip_number: string;
  /** YYYY-MM-DD */
  slip_date: string;
  slip: File;
}

export interface DepositSendResult {
  id: string;
  status: 'in_transit' | 'confirmed';
  /** reconciled at once against an already imported statement line */
  matched: boolean;
}

export interface DepositActionResult {
  id: string;
  status: DepositStatus;
}

// ================================================================ reconciliation

export type LineStatus = 'unmatched' | 'matched' | 'ignored' | 'disputed';
export type LineDirection = 'credit' | 'debit';
export type MatchType = 'deposit' | 'gateway' | 'reversement';
export type StatementFormat = 'mt940' | 'camt053';

/** GET /treasury/bank/reconciliation/summary */
export interface ReconciliationSummary {
  unmatched: number;
  /** unmatched lines older than max_days */
  overdue: number;
  unmatched_credits: number;
  unmatched_debits: number;
  disputed: number;
  deposits_in_transit: number;
  deposits_discrepancy: number;
  max_days: number;
  can_import: boolean;
}

/** GET /treasury/bank/accounts → items[] */
export interface BankAccountRow {
  id: string;
  entity_code: string;
  bank_code: string;
  label: string;
  account_masked: string | null;
  is_mock: boolean;
  last_statement: string | null;
}

export interface ImportedStatement {
  id: string;
  account_id: string;
  bank_code: string;
  statement_ref: string;
  lines: number;
  /** null: first statement of the account (nothing to chain with) */
  continuity_ok: boolean | null;
  opening_date: string;
  closing_date: string;
}

/** POST /treasury/bank/statements/import (201) */
export interface StatementImportResult {
  statements: ImportedStatement[];
  lines: number;
  auto_matched: number;
}

export interface StatementRow {
  id: string;
  account_id: string;
  bank_code: string;
  entity_code: string;
  format: StatementFormat;
  statement_ref: string;
  opening_balance: number;
  opening_date: string;
  closing_balance: number;
  closing_date: string;
  lines_count: number;
  continuity_ok: boolean | null;
  imported_at: string;
  imported_by_name: string | null;
  unmatched: number;
}

export interface StatementPage {
  total: number;
  items: StatementRow[];
}

export interface StatementLine {
  id: string;
  statement_id: string;
  account_id: string;
  bank_code: string;
  entity_code: string;
  value_date: string;
  /** signed: credit > 0, debit < 0 */
  amount: number;
  currency: string;
  bank_reference: string | null;
  customer_reference: string | null;
  description: string;
  match_status: LineStatus;
  match_type: MatchType | null;
  deposit_id: string | null;
  bank_transaction_id: string | null;
  reversement_batch_id: string | null;
  matched_at: string | null;
  note: string | null;
  /** null with matched_at set = automatic match */
  matched_by_name: string | null;
  age_days: number;
}

export interface StatementLinePage {
  total: number;
  items: StatementLine[];
}

export interface LineFilters {
  status: LineStatus | null;
  direction: LineDirection | null;
  account_id: string | null;
  q: string;
}

export interface DepositCandidate {
  id: string;
  reference: string;
  entity_code: string;
  expected_amount: number;
  slip_number: string | null;
  slip_date: string | null;
}

export interface GatewayCandidate {
  id: string;
  bank_reference: string | null;
  amount: number;
  bank_transaction_date: string | null;
  service_payment_id: string | null;
}

export interface ReversementCandidate {
  id: string;
  reference: string;
  beneficiary_entity_code: string;
  total_amount: number;
  transfer_reference: string | null;
  value_date: string | null;
  status: string;
}

/** GET /treasury/bank/statement-lines/{id}/candidates */
export interface LineCandidates {
  deposit: DepositCandidate[];
  gateway: GatewayCandidate[];
  reversement: ReversementCandidate[];
}

export interface LineMatchInput {
  match_type: MatchType;
  target_id: string;
  note: string;
}

export interface LineMatchResult {
  id: string;
  match_status: 'matched';
  match_type: MatchType;
  /** deposit match: the deposit is confirmed (same amount) or in discrepancy */
  deposit_status: 'confirmed' | 'discrepancy' | null;
}

export interface LineStatusInput {
  status: 'ignored' | 'disputed';
  note: string;
}
