/**
 * Pure helpers of the reversement screens (F3). UI mirrors of the API rules
 * (reversement_service.py) — the API re-checks every one of them.
 */

import type {
  ReversementAction,
  ReversementBatchDetail,
  ReversementPendingItem,
  ReversementPolicy,
  ReversementPolicyRow,
  ReversementStatus,
  ReversementSummary,
} from '../types/reversement';

export const REVERSEMENT_STATUSES: readonly ReversementStatus[] = [
  'draft',
  'submitted',
  'approved',
  'executed',
  'confirmed',
  'cancelled',
];
export const LIVE_STATUSES: readonly ReversementStatus[] = ['draft', 'submitted', 'approved'];

export const REASON_MIN = 10;
export const REASON_MAX = 1000;
export const TRANSFER_REFERENCE_MIN = 4;
export const TRANSFER_REFERENCE_MAX = 100;
export const PERIOD_MAX_DAYS = 366;
export const VALUE_DATE_PAST_DAYS = 60;
export const VALUE_DATE_FUTURE_DAYS = 5;
export const MAX_PROOF_BYTES = 5 * 1024 * 1024;
export const PROOF_MIME_TYPES = ['application/pdf', 'image/png', 'image/jpeg'] as const;
export const PROOF_ACCEPT = '.pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg';
export const LINES_PAGE_SIZE = 50;

/** Stable codes the reversement API answers (HTTP detail string). */
export const REVERSEMENT_ERROR_CODES = [
  'FORBIDDEN',
  'ENTITY_NOT_FOUND',
  'INVALID_ENTITY',
  'SAME_ENTITY',
  'INVALID_STATUS',
  'FOUR_EYES',
  'BATCH_ALREADY_EXISTS_FOR_PERIOD',
  'SHARES_ALREADY_IN_BATCH',
  'SHARES_CHANGED',
  'NOTHING_TO_TRANSFER',
  'NEGATIVE_BALANCE',
  'NO_REVERSEMENT_ACCOUNT',
  'MOCK_ACCOUNT_IN_PRODUCTION',
  'BENEFICIARY_NOT_TRANSFER',
  'TREASURY_IS_STATE_BUDGET',
  'INVALID_POLICY',
  'INVALID_PERIOD',
  'PERIOD_NOT_CLOSED',
  'PERIOD_TOO_LONG',
  'TRANSFER_REFERENCE_REQUIRED',
  'INVALID_VALUE_DATE',
  'INVALID_SOURCE_ACCOUNT',
  'PROOF_REQUIRED',
  'PROOF_TYPE_NOT_ALLOWED',
  'PROOF_TOO_LARGE',
  'PROOF_NOT_FOUND',
  'REASON_REQUIRED',
  'STORAGE_UNAVAILABLE',
  'DOCUMENT_GENERATION_FAILED',
  'REVERSEMENT_NOT_FOUND',
] as const;
export type ReversementErrorCode = (typeof REVERSEMENT_ERROR_CODES)[number];

const KNOWN = new Set<string>(REVERSEMENT_ERROR_CODES);

/** Stable code carried by an API error detail, or null. */
export function reversementErrorCode(detail: string | undefined | null): ReversementErrorCode | null {
  const code = (detail || '').trim();
  return KNOWN.has(code) ? (code as ReversementErrorCode) : null;
}

// ------------------------------------------------------------ dates

const pad = (n: number) => String(n).padStart(2, '0');

/** Local calendar date as YYYY-MM-DD (never shifted by the time zone). */
export function isoDate(d: Date): string {
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/** Parse YYYY-MM-DD as a local date (null when malformed). */
export function parseIsoDate(value: string): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value || '');
  if (!m) return null;
  const d = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
  return d.getMonth() === Number(m[2]) - 1 ? d : null;
}

function addDays(d: Date, days: number): Date {
  const r = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  r.setDate(r.getDate() + days);
  return r;
}

const dayDiff = (a: Date, b: Date) => Math.round((b.getTime() - a.getTime()) / 86_400_000);

/** Default period of a batch: the whole previous month. */
export function previousMonth(today: Date = new Date()): { start: string; end: string } {
  const end = new Date(today.getFullYear(), today.getMonth(), 0);
  const start = new Date(end.getFullYear(), end.getMonth(), 1);
  return { start: isoDate(start), end: isoDate(end) };
}

export type PeriodError = 'INVALID_PERIOD' | 'PERIOD_NOT_CLOSED' | 'PERIOD_TOO_LONG';

/** Same order as validate_period(): end ≥ start, end < today, ≤ 366 days. */
export function periodError(start: string, end: string, today: Date = new Date()): PeriodError | null {
  const s = parseIsoDate(start);
  const e = parseIsoDate(end);
  if (!s || !e || e < s) return 'INVALID_PERIOD';
  if (isoDate(e) >= isoDate(today)) return 'PERIOD_NOT_CLOSED';
  if (dayDiff(s, e) > PERIOD_MAX_DAYS) return 'PERIOD_TOO_LONG';
  return null;
}

/** Accepted value dates: [max(period_end, today-60), today+5]. */
export function valueDateBounds(periodEnd: string, today: Date = new Date()): { min: string; max: string } {
  const floor = isoDate(addDays(today, -VALUE_DATE_PAST_DAYS));
  const min = periodEnd > floor ? periodEnd : floor;
  return { min, max: isoDate(addDays(today, VALUE_DATE_FUTURE_DAYS)) };
}

export function valueDateValid(value: string, periodEnd: string, today: Date = new Date()): boolean {
  if (!parseIsoDate(value)) return false;
  const { min, max } = valueDateBounds(periodEnd, today);
  return value >= min && value <= max;
}

// ------------------------------------------------------------ proof

export type ProofError = 'PROOF_REQUIRED' | 'PROOF_TYPE_NOT_ALLOWED' | 'PROOF_TOO_LARGE';

/** Client-side pre-check of the proof file (the API sniffs magic bytes). */
export function proofError(file: Pick<File, 'type' | 'size' | 'name'> | null | undefined): ProofError | null {
  if (!file || file.size === 0) return 'PROOF_REQUIRED';
  const ext = file.name.toLowerCase().split('.').pop() || '';
  const typeOk =
    (PROOF_MIME_TYPES as readonly string[]).includes(file.type) || ['pdf', 'png', 'jpg', 'jpeg'].includes(ext);
  if (!typeOk) return 'PROOF_TYPE_NOT_ALLOWED';
  if (file.size > MAX_PROOF_BYTES) return 'PROOF_TOO_LARGE';
  return null;
}

// ------------------------------------------------------------ accounts / status

/** Fictitious placeholder account (MOCK-… number or flagged by the API). */
export function isMockAccount(masked: string | null | undefined, flag?: boolean | null): boolean {
  return !!flag || (masked || '').trim().toUpperCase().startsWith('MOCK-');
}

/** Semantic-token classes of a status badge. */
export const STATUS_CLASS: Record<ReversementStatus, string> = {
  draft: 'bg-muted text-muted-foreground',
  submitted: 'bg-info-subtle text-info-subtle-foreground',
  approved: 'bg-warning-subtle text-warning-subtle-foreground',
  executed: 'bg-primary text-primary-foreground',
  confirmed: 'bg-success-subtle text-success-subtle-foreground',
  cancelled: 'bg-destructive-subtle text-destructive-subtle-foreground',
};

// ------------------------------------------------------------ actions

export const can = (detail: Pick<ReversementBatchDetail, 'permissions'>, action: ReversementAction) =>
  detail.permissions.includes(action);

export type BlockedReason = 'fourEyesApprove' | 'fourEyesConfirm' | null;

/**
 * Why an approver sees no decision button: the API withholds approve/return
 * from the batch's creator/submitter and confirm from its executor.
 */
export function blockedReason(
  detail: Pick<ReversementBatchDetail, 'status' | 'permissions'>,
  canApprove: boolean,
): BlockedReason {
  if (!canApprove) return null;
  if (detail.status === 'submitted' && !detail.permissions.includes('approve')) return 'fourEyesApprove';
  if (detail.status === 'executed' && !detail.permissions.includes('confirm')) return 'fourEyesConfirm';
  return null;
}

// ------------------------------------------------------------ KPIs

/** Live batches (draft + submitted + approved) of a summary. */
export const liveCount = (s: Pick<ReversementSummary, 'by_status'>) =>
  LIVE_STATUSES.reduce((n, st) => n + (s.by_status[st]?.count ?? 0), 0);

/** Amount still to transfer in live batches. */
export const liveAmount = (s: Pick<ReversementSummary, 'by_status'>) =>
  LIVE_STATUSES.reduce((n, st) => n + (s.by_status[st]?.amount ?? 0), 0);

export interface BeneficiaryOption {
  code: string;
  name: string;
}

/**
 * Beneficiaries of the batch filter: entities whose effective policy is
 * transfer (policies, treasury.manage_settings), else the pairs of /pending.
 */
export function beneficiaryOptions(
  policies: Pick<ReversementPolicyRow, 'entity_code' | 'name' | 'effective_policy'>[] | undefined,
  pending: Pick<ReversementPendingItem, 'beneficiary_entity_code' | 'beneficiary_name'>[] | undefined,
): BeneficiaryOption[] {
  const map = new Map<string, string>();
  if (policies && policies.length > 0) {
    for (const p of policies) if (p.effective_policy === 'transfer') map.set(p.entity_code, p.name);
  } else {
    for (const p of pending ?? []) map.set(p.beneficiary_entity_code, p.beneficiary_name);
  }
  return Array.from(map, ([code, name]) => ({ code, name })).sort((a, b) => a.name.localeCompare(b.name));
}

export const SEARCH_MAX = 60;

// ------------------------------------------------------------ policies

export type PolicyChoice = ReversementPolicy | 'inherit';
export const POLICY_CHOICES: readonly PolicyChoice[] = ['inherit', 'transfer', 'state_budget'];

export const policyChoice = (row: Pick<ReversementPolicyRow, 'own_policy'>): PolicyChoice => row.own_policy ?? 'inherit';

/** Effective policy comes from the parent (or the State-budget default). */
export const isInherited = (row: Pick<ReversementPolicyRow, 'own_policy'>) => row.own_policy == null;

/** Transfer policy without any reversement account: batches cannot be submitted. */
export const missingAccount = (row: Pick<ReversementPolicyRow, 'effective_policy' | 'has_account'>) =>
  row.effective_policy === 'transfer' && !row.has_account;

/** The Treasury itself is always State budget (TREASURY_IS_STATE_BUDGET). */
export const choiceAllowed = (entityCode: string, choice: PolicyChoice) =>
  !(entityCode.toUpperCase() === 'TESORO' && choice === 'transfer');

// ------------------------------------------------------------ formatting

export function formatMoney(value: number | null | undefined, locale: string, currency = 'XAF'): string {
  if (value == null) return '—';
  return `${new Intl.NumberFormat(locale, { maximumFractionDigits: 0 }).format(value)} ${currency}`;
}

export function formatDate(value: string | null | undefined, locale: string): string {
  if (!value) return '—';
  const d = /^\d{4}-\d{2}-\d{2}$/.test(value) ? parseIsoDate(value) : new Date(value);
  return d && !Number.isNaN(d.getTime()) ? d.toLocaleDateString(locale) : '—';
}

export function formatDateTime(value: string | null | undefined, locale: string): string {
  if (!value) return '—';
  const d = new Date(value);
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString(locale, { dateStyle: 'short', timeStyle: 'short' });
}

/** Actions written in reversement_events (service `_event` calls). */
export const EVENT_ACTIONS = [
  'created',
  'refreshed',
  'submitted',
  'returned',
  'approved',
  'executed',
  'confirmed',
  'cancelled',
  'overdue_alert',
] as const;
export const isKnownEvent = (action: string): action is (typeof EVENT_ACTIONS)[number] =>
  (EVENT_ACTIONS as readonly string[]).includes(action);
