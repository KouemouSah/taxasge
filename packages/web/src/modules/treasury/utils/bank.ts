/**
 * Pure helpers of the bank deposit and reconciliation screens (F4). UI
 * mirrors of the API rules (deposit_service.py, bank_reconciliation_service.py)
 * — the API re-checks every one of them.
 */

import type {
  DepositAccount,
  DepositAction,
  DepositDetail,
  DepositStatus,
  DepositSummary,
  EligibleSession,
  LineDirection,
  LineStatus,
  MatchType,
  StatementLine,
} from '../types/bank';
import { MAX_PROOF_BYTES, PROOF_MIME_TYPES, isoDate, parseIsoDate } from './reversement';

export const DEPOSIT_STATUSES: readonly DepositStatus[] = [
  'prepared',
  'in_transit',
  'discrepancy',
  'confirmed',
  'cancelled',
];
/** Deposits still holding their sessions (deposit_service.LIVE). */
export const LIVE_DEPOSIT_STATUSES: readonly DepositStatus[] = ['prepared', 'in_transit', 'discrepancy'];

export const LINE_STATUSES: readonly LineStatus[] = ['unmatched', 'matched', 'ignored', 'disputed'];
export const LINE_DIRECTIONS: readonly LineDirection[] = ['credit', 'debit'];
export const MATCH_TYPES: readonly MatchType[] = ['deposit', 'gateway', 'reversement'];

export const NOTE_MIN = 10;
export const NOTE_MAX = 1000;
export const NOTES_MAX = 1000;
export const SLIP_NUMBER_MIN = 3;
export const SLIP_NUMBER_MAX = 64;
export const MAX_SESSIONS = 200;
export const SEARCH_MAX = 60;
export const MAX_SLIP_BYTES = MAX_PROOF_BYTES;
export const SLIP_ACCEPT = '.pdf,.png,.jpg,.jpeg,application/pdf,image/png,image/jpeg';
export const MAX_STATEMENT_BYTES = 5 * 1024 * 1024;
/** MT940 (.sta / .txt / .940) or CAMT.053 (.xml). The API detects the format from the content. */
export const STATEMENT_ACCEPT = '.sta,.txt,.940,.xml,text/plain,application/xml,text/xml';

// ------------------------------------------------------------ error codes

/** Stable codes the bank API answers (HTTP detail string). */
export const BANK_ERROR_CODES = [
  // access / lookup
  'FORBIDDEN',
  'NOT_FOUND',
  'ENTITY_NOT_FOUND',
  'DEPOSIT_NOT_FOUND',
  'LINE_NOT_FOUND',
  'INVALID_STATUS',
  'FOUR_EYES',
  // deposit preparation
  'NO_SESSIONS',
  'TOO_MANY_SESSIONS',
  'SESSION_NOT_FOUND',
  'SESSION_NOT_BOOKED',
  'SESSION_ALREADY_IN_DEPOSIT',
  'SESSIONS_OF_SEVERAL_ENTITIES',
  'NOTHING_TO_DEPOSIT',
  'INVALID_DESTINATION_ACCOUNT',
  'INVALID_CARRIER',
  'MOCK_ACCOUNT_IN_PRODUCTION',
  // deposit sending / confirmation
  'SLIP_NUMBER_REQUIRED',
  'INVALID_SLIP_DATE',
  'DOCUMENT_REQUIRED',
  'DOCUMENT_TYPE_NOT_ALLOWED',
  'DOCUMENT_TOO_LARGE',
  'NO_SLIP',
  'INVALID_AMOUNT',
  'JUSTIFICATION_REQUIRED',
  'REASON_REQUIRED',
  'STORAGE_UNAVAILABLE',
  'DOCUMENT_GENERATION_FAILED',
  // statement import
  'EMPTY',
  'FILE_TOO_LARGE',
  'CURRENCY_NOT_SUPPORTED',
  'ACCOUNT_UNKNOWN',
  'ACCOUNT_AMBIGUOUS',
  'STATEMENT_ALREADY_IMPORTED',
  'LINES_ALREADY_IMPORTED',
  // statement parser (StatementError → STATEMENT_<code>)
  'STATEMENT_EMPTY',
  'STATEMENT_ENCODING',
  'STATEMENT_UNKNOWN_FORMAT',
  'STATEMENT_UNSAFE_XML',
  'STATEMENT_BALANCE_MISMATCH',
  'STATEMENT_CURRENCY_MISMATCH',
  'STATEMENT_MULTIPLE_CURRENCIES',
  'STATEMENT_TOO_MANY_LINES',
  'STATEMENT_INVALID_ARGUMENT',
  'STATEMENT_PARSER_ERROR',
  /** every STATEMENT_MALFORMED_<part> code (MT940 tag / CAMT element) */
  'STATEMENT_MALFORMED',
  /** any other STATEMENT_* code */
  'STATEMENT_INVALID',
  // manual queue
  'LINE_NOT_UNMATCHED',
  'INVALID_MATCH_TYPE',
  'INVALID_TARGET',
  'AMOUNT_MISMATCH',
  'TARGET_ALREADY_MATCHED',
  'INVALID_DIRECTION',
] as const;
export type BankErrorCode = (typeof BANK_ERROR_CODES)[number];

const KNOWN = new Set<string>(BANK_ERROR_CODES);

/**
 * Stable code carried by an API error detail, or null. Malformed-statement
 * codes (STATEMENT_MALFORMED_61, STATEMENT_MALFORMED_XML…) share one message;
 * an unknown STATEMENT_* code still says the file was refused.
 */
export function bankErrorCode(detail: string | undefined | null): BankErrorCode | null {
  const code = (detail || '').trim();
  if (KNOWN.has(code)) return code as BankErrorCode;
  if (code.startsWith('STATEMENT_MALFORMED_')) return 'STATEMENT_MALFORMED';
  if (/^STATEMENT_[A-Z0-9_]+$/.test(code)) return 'STATEMENT_INVALID';
  return null;
}

// ------------------------------------------------------------ dates

/** Calendar date (YYYY-MM-DD) in Malabo — the API's business day. */
export function malaboDate(value: Date | string): string | null {
  const d = typeof value === 'string' ? new Date(value) : value;
  if (Number.isNaN(d.getTime())) return null;
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: 'Africa/Malabo',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }).format(d);
}

/**
 * Accepted slip dates (deposit_service.send): from the day before the
 * preparation (Malabo) to today, never in the future.
 */
export function slipDateBounds(preparedAt: string, now: Date = new Date()): { min: string; max: string } {
  const max = malaboDate(now) as string;
  const prepared = parseIsoDate(malaboDate(preparedAt) ?? '');
  if (!prepared) return { min: max, max };
  prepared.setDate(prepared.getDate() - 1);
  return { min: isoDate(prepared), max };
}

export function slipDateValid(value: string, preparedAt: string, now: Date = new Date()): boolean {
  if (!parseIsoDate(value)) return false;
  const { min, max } = slipDateBounds(preparedAt, now);
  return value >= min && value <= max;
}

// ------------------------------------------------------------ files

export type SlipFileError = 'DOCUMENT_REQUIRED' | 'DOCUMENT_TYPE_NOT_ALLOWED' | 'DOCUMENT_TOO_LARGE';

/** Client-side pre-check of the slip scan (the API sniffs magic bytes). */
export function slipFileError(file: Pick<File, 'type' | 'size' | 'name'> | null | undefined): SlipFileError | null {
  if (!file || file.size === 0) return 'DOCUMENT_REQUIRED';
  const ext = file.name.toLowerCase().split('.').pop() || '';
  const typeOk =
    (PROOF_MIME_TYPES as readonly string[]).includes(file.type) || ['pdf', 'png', 'jpg', 'jpeg'].includes(ext);
  if (!typeOk) return 'DOCUMENT_TYPE_NOT_ALLOWED';
  if (file.size > MAX_SLIP_BYTES) return 'DOCUMENT_TOO_LARGE';
  return null;
}

export type StatementFileError = 'EMPTY' | 'FILE_TOO_LARGE';

/** Size pre-check of a statement file; the format is detected by the API. */
export function statementFileError(file: Pick<File, 'size'> | null | undefined): StatementFileError | null {
  if (!file || file.size === 0) return 'EMPTY';
  if (file.size > MAX_STATEMENT_BYTES) return 'FILE_TOO_LARGE';
  return null;
}

// ------------------------------------------------------------ deposits

/** Semantic-token classes of a deposit status badge. */
export const DEPOSIT_STATUS_CLASS: Record<DepositStatus, string> = {
  prepared: 'bg-secondary text-secondary-foreground',
  in_transit: 'bg-info-subtle text-info-subtle-foreground',
  discrepancy: 'bg-destructive-subtle text-destructive-subtle-foreground',
  confirmed: 'bg-success-subtle text-success-subtle-foreground',
  cancelled: 'bg-muted text-muted-foreground',
};

/** Semantic-token classes of a statement line status badge. */
export const LINE_STATUS_CLASS: Record<LineStatus, string> = {
  unmatched: 'bg-warning-subtle text-warning-subtle-foreground',
  matched: 'bg-success-subtle text-success-subtle-foreground',
  ignored: 'bg-muted text-muted-foreground',
  disputed: 'bg-destructive-subtle text-destructive-subtle-foreground',
};

export const canDeposit = (detail: Pick<DepositDetail, 'permissions'>, action: DepositAction) =>
  detail.permissions.includes(action);

/**
 * The internal slip PDF is listed by the API for every deposit but refused
 * once the deposit is cancelled (deposit_documents: INVALID_STATUS).
 */
export const slipPdfAvailable = (detail: Pick<DepositDetail, 'permissions' | 'status'>) =>
  detail.permissions.includes('slip_pdf') && detail.status !== 'cancelled';

/** Live deposits (prepared + in transit + discrepancy) of a summary. */
export const liveDepositCount = (s: Pick<DepositSummary, 'by_status'>) =>
  LIVE_DEPOSIT_STATUSES.reduce((n, st) => n + (s.by_status[st]?.count ?? 0), 0);

export interface EntitySessions {
  entity_code: string;
  sessions: EligibleSession[];
  amount: number;
}

/**
 * Eligible sessions grouped by entity (a deposit holds sessions of ONE
 * entity), entities sorted by code, sessions in API order (booked_at).
 */
export function groupSessionsByEntity(sessions: readonly EligibleSession[]): EntitySessions[] {
  const map = new Map<string, EntitySessions>();
  for (const s of sessions) {
    const g = map.get(s.entity_code) ?? { entity_code: s.entity_code, sessions: [], amount: 0 };
    g.sessions.push(s);
    g.amount += s.amount;
    map.set(s.entity_code, g);
  }
  return Array.from(map.values()).sort((a, b) => a.entity_code.localeCompare(b.entity_code));
}

/** Sum of the selected sessions (only those of the group). */
export function selectionTotal(group: Pick<EntitySessions, 'sessions'>, selected: readonly string[]): number {
  const ids = new Set(selected);
  return group.sessions.reduce((n, s) => n + (ids.has(s.id) ? s.amount : 0), 0);
}

/** Toggle one session; ids outside the group are dropped (single entity). */
export function toggleSession(group: Pick<EntitySessions, 'sessions'>, selected: readonly string[], id: string): string[] {
  const inGroup = new Set(group.sessions.map((s) => s.id));
  if (!inGroup.has(id)) return selected.filter((s) => inGroup.has(s));
  const next = new Set(selected.filter((s) => inGroup.has(s)));
  if (next.has(id)) next.delete(id);
  else next.add(id);
  return group.sessions.map((s) => s.id).filter((s) => next.has(s));
}

/** Default destination: the usable primary collection account, else the first usable one. */
export function defaultAccountId(accounts: readonly Pick<DepositAccount, 'id' | 'usable' | 'is_primary_collection'>[]): string {
  const usable = accounts.filter((a) => a.usable);
  return (usable.find((a) => a.is_primary_collection) ?? usable[0])?.id ?? '';
}

/** Carrier select value meaning "the preparer carries the cash" (API default). */
export const SELF_CARRIER = 'self';

/** `carried_by` sent to POST /deposits: null lets the API use the preparer. */
export const carriedByPayload = (value: string): string | null => (value && value !== SELF_CARRIER ? value : null);

/** Actions written in bank_deposit_events (service `_event` calls). */
export const DEPOSIT_EVENT_ACTIONS = ['prepared', 'sent', 'confirmed', 'discrepancy', 'resolved', 'cancelled'] as const;
export const isKnownDepositEvent = (action: string): action is (typeof DEPOSIT_EVENT_ACTIONS)[number] =>
  (DEPOSIT_EVENT_ACTIONS as readonly string[]).includes(action);

/** Human part of an event's details (reason, note, slip number), or null. */
export function eventText(details: Record<string, unknown> | null | undefined): string | null {
  for (const key of ['reason', 'note', 'slip_number'] as const) {
    const v = details?.[key];
    if (typeof v === 'string' && v.trim()) return v;
  }
  return null;
}

/** Bank amount differs from the expected one (signed: bank − expected). */
export function depositGap(d: Pick<DepositDetail, 'expected_amount' | 'confirmed_amount'>): number | null {
  return d.confirmed_amount == null ? null : d.confirmed_amount - d.expected_amount;
}

// ------------------------------------------------------------ statement lines

export const lineDirection = (line: Pick<StatementLine, 'amount'>): LineDirection =>
  line.amount < 0 ? 'debit' : 'credit';

/** Unmatched for longer than the reconciliation delay (RECONCILIATION_MAX_DAYS). */
export const lineOverdue = (line: Pick<StatementLine, 'match_status' | 'age_days'>, maxDays: number) =>
  line.match_status === 'unmatched' && line.age_days > maxDays;

/** Candidate types offered for a line: credits ↔ deposit / gateway, debits ↔ reversement. */
export const matchTypesFor = (line: Pick<StatementLine, 'amount'>): MatchType[] =>
  line.amount < 0 ? ['reversement'] : ['deposit', 'gateway'];

/** Line actions of the manual queue (set_status: dispute also after a match). */
export function lineActions(line: Pick<StatementLine, 'match_status'>): Array<'match' | 'ignore' | 'dispute'> {
  if (line.match_status === 'unmatched') return ['match', 'ignore', 'dispute'];
  if (line.match_status === 'matched') return ['dispute'];
  return [];
}
