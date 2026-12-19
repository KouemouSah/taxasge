/**
 * Cash module types (phase E) — drawers, remittance, count, reports.
 * Mirrors /api/v1/treasury/cash/* (snake_case kept: values come straight
 * from the backend serializer, money as numbers in XAF).
 */

export type CashKind = 'counter' | 'field';

export type CashSessionStatus =
  | 'open'
  | 'closed'
  | 'remitted'
  | 'counted'
  | 'booked'
  | 'discrepancy'
  | 'cancelled';

export type CashBlockReason = 'CASH_BLOCKED_UNREMITTED' | 'CASH_BLOCKED_CEILING';

/** XAF denominations configured by the treasury (rule CASH_DENOMINATIONS_XAF). */
export interface CashDenominations {
  notes: number[];
  coins: number[];
}

/** Pieces per denomination; keys are the denomination as a string. */
export interface Billetage {
  notes: Record<string, number>;
  coins: Record<string, number>;
}

export interface CashBlockStatus {
  blocked: boolean;
  reason: CashBlockReason | null;
  overdue_since: string | null;
  held: number;
  max_held: number | null;
  max_hours: number;
  lifted_until: string | null;
}

export interface CashSession {
  id: string;
  session_number: string;
  agent_id: string;
  entity_code: string;
  treasury_location_id: string | null;
  kind: CashKind;
  mission_id: string | null;
  business_date: string;
  status: CashSessionStatus;
  is_historical: boolean;
  opening_float: number;
  expected_cash: number;
  expected_check: number;
  check_count: number;
  payments_count: number;
  declared_cash: number | null;
  declared_check: number | null;
  counted_cash: number | null;
  counted_check: number | null;
  variance: number | null;
  variance_cash?: number | null;
  variance_check?: number | null;
  opened_at: string;
  closed_at: string | null;
  remitted_at: string | null;
  counted_at: string | null;
  booked_at: string | null;
  notes: string | null;
  resolution_justification?: string | null;
}

export interface CashCurrent {
  sessions: CashSession[];
  blocks: Record<CashKind, CashBlockStatus>;
  open: Record<CashKind, CashSession | null>;
  denominations: CashDenominations;
}

export interface CashLedgerLine {
  id: string;
  entry_type: string;
  method: string;
  amount: number;
  reason: string | null;
  created_at: string;
  payment_reference: string | null;
  receipt_number: string | null;
  accounting_status: string | null;
  workflow_status: string | null;
}

export interface CashCount {
  count_no: number;
  role: string;
  denominations: Billetage | null;
  cash_total: number;
  check_count: number;
  check_total: number;
  variance: number | null;
  variance_check: number | null;
  justification: string | null;
  created_at: string;
  counted_by_name: string | null;
}

export interface CashSessionDetail extends CashSession {
  agent_name: string | null;
  site_name: string | null;
  counted_by_name: string | null;
  resolved_by_name: string | null;
  expected_cash_total: number;
  ledger: CashLedgerLine[];
  counts: CashCount[];
  arqueo_available: boolean;
}

export interface CashQueueItem {
  id: string;
  session_number: string;
  kind: CashKind;
  status: CashSessionStatus;
  business_date: string;
  entity_code: string;
  treasury_location_id: string | null;
  site_name: string | null;
  agent_id: string;
  agent_name: string | null;
  mission_id: string | null;
  expected_total: number;
  expected_check: number;
  check_count: number;
  payments_count: number;
  declared_cash: number | null;
  declared_check: number | null;
  variance: number | null;
  opened_at: string;
  closed_at: string | null;
  remitted_at: string | null;
}

export interface CashQueuePage {
  items: CashQueueItem[];
  next_cursor: string | null;
  counts: Record<string, { count: number; amount: number }>;
}

export interface CashQueueParams {
  status?: CashSessionStatus[];
  kind?: CashKind;
  site?: string;
  cursor?: string | null;
  limit?: number;
}

export interface CashRemitQr {
  session_number: string;
  payload: string;
  qr_png_base64: string | null;
}

export interface CashCountResult {
  session: CashSession;
  booked: boolean;
  count_no?: number;
  replayed: boolean;
  variance?: number;
}

export interface CashTenderInput {
  billetage: Billetage;
  check_count: number;
  check_total: number;
}

// ----------------------------------------------------------------- stats

export interface CashStatsTotals {
  sessions_open: number;
  sessions_closed: number;
  sessions_remitted: number;
  sessions_discrepancy: number;
  sessions_booked: number;
  cash_unremitted: number;
  /** XAF handed over, awaiting the supervisor count (amount, not a count). */
  cash_remitted_pending: number;
  cash_booked: number;
  checks_booked: number;
  variance_total: number;
  variance_abs_total: number;
  /** 0.0 when sessions_booked == 0: display "—" then (see cleanRateDisplay). */
  clean_rate: number;
  avg_remittance_delay_hours: number | null;
  blocked_agents: number;
}

export interface CashStats {
  period: { from: string; to: string };
  totals: CashStatsTotals;
  by_site: Array<{
    site_id: string | null;
    site_name: string | null;
    entity_code: string;
    cash_unremitted: number;
    cash_booked: number;
    variance_total: number;
    sessions_discrepancy: number;
  }>;
  by_agent: Array<{
    agent_id: string;
    agent_name: string | null;
    kind: CashKind;
    cash_unremitted: number;
    oldest_unremitted_hours: number | null;
    variance_total: number;
    sessions_booked: number;
    blocked: boolean;
  }>;
  by_beneficiary: Array<{ entity_code: string; amount_booked: number }>;
  daily: Array<{ date: string; cash_booked: number; variance_total: number }>;
}

export interface CashStatsParams {
  date_from?: string;
  date_to?: string;
  site_id?: string;
  entity_code?: string;
  kind?: CashKind;
}
