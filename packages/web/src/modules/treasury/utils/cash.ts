/**
 * Pure helpers of the cash module (phase E): billetage arithmetic, variance,
 * remittance QR input, stats formatting. Free of React for unit tests.
 */

import type { Billetage, CashDenominations, CashSessionStatus, CashStatsTotals } from '../types/cash';

/** Prefix of the signed remittance QR (backend cash_remittance_service). */
export const CASH_QR_PREFIX = 'FACILCASH|';

/** Statuses in which the agent still holds (or has not handed over) the money. */
export const UNREMITTED_STATUSES: ReadonlySet<CashSessionStatus> = new Set<CashSessionStatus>(['open', 'closed']);

/** Statuses waiting for the supervisor. */
export const TO_COUNT_STATUSES: ReadonlySet<CashSessionStatus> = new Set<CashSessionStatus>(['remitted', 'discrepancy']);

/**
 * Normalise the denominations rule: positive integers, unique, sorted
 * descending. A malformed rule yields empty lists (the grid then only offers
 * the checks fields) instead of crashing the counter.
 */
export function parseDenominations(raw: unknown): CashDenominations {
  const pick = (v: unknown): number[] => {
    if (!Array.isArray(v)) return [];
    const nums = v
      .map((x) => (typeof x === 'string' ? Number(x) : x))
      .filter((x): x is number => typeof x === 'number' && Number.isInteger(x) && x > 0);
    return Array.from(new Set(nums)).sort((a, b) => b - a);
  };
  const obj = (raw ?? {}) as Record<string, unknown>;
  return { notes: pick(obj.notes), coins: pick(obj.coins) };
}

export function emptyBilletage(): Billetage {
  return { notes: {}, coins: {} };
}

/** Pieces typed by the user: non-negative integers only (empty → 0). */
export function parsePieces(value: string): number {
  const v = value.trim();
  if (!/^\d{1,7}$/.test(v)) return 0;
  return Number(v);
}

export function setPieces(b: Billetage, kind: 'notes' | 'coins', denomination: number, pieces: number): Billetage {
  const next = { ...b[kind] };
  if (pieces > 0) next[String(denomination)] = pieces;
  else delete next[String(denomination)];
  return { ...b, [kind]: next };
}

/** Total amount of a billetage (notes + coins). */
export function billetageTotal(b: Billetage | null | undefined): number {
  if (!b) return 0;
  let total = 0;
  for (const kind of ['notes', 'coins'] as const) {
    for (const [denom, pieces] of Object.entries(b[kind] ?? {})) {
      const d = Number(denom);
      const p = Number(pieces);
      if (Number.isFinite(d) && Number.isFinite(p) && p > 0) total += d * p;
    }
  }
  return total;
}

/** Pieces count of a billetage (for the summary line). */
export function billetagePieces(b: Billetage | null | undefined): number {
  if (!b) return 0;
  return [...Object.values(b.notes ?? {}), ...Object.values(b.coins ?? {})]
    .reduce((s, p) => s + (Number(p) > 0 ? Number(p) : 0), 0);
}

/** Only denominations with pieces, as sent to the API. */
export function billetagePayload(b: Billetage): Billetage {
  const clean = (m: Record<string, number>) =>
    Object.fromEntries(Object.entries(m).filter(([, p]) => Number(p) > 0));
  return { notes: clean(b.notes), coins: clean(b.coins) };
}

export type VarianceState = 'exact' | 'over' | 'short';

/** counted − expected (XAF), with its direction. */
export function variance(counted: number, expected: number): { amount: number; state: VarianceState } {
  const amount = Math.round((counted - expected) * 100) / 100;
  return { amount, state: amount === 0 ? 'exact' : amount > 0 ? 'over' : 'short' };
}

/** Within the configured tolerance (absolute XAF, default 0). */
export function withinTolerance(amount: number, tolerance = 0): boolean {
  return Math.abs(amount) <= Math.max(0, tolerance);
}

/**
 * Scanner / paste input of a remittance QR. Scanners in keyboard-wedge mode
 * add CR/LF or change the prefix case; the signed payload is sent whole (the
 * backend checks its HMAC token).
 */
export function parseCashQr(raw: string | null | undefined): string | null {
  const value = (raw ?? '').replace(/[\r\n\t]+/g, '').trim();
  if (!value.toUpperCase().startsWith(CASH_QR_PREFIX)) return null;
  const payload = CASH_QR_PREFIX + value.slice(CASH_QR_PREFIX.length);
  return payload.length >= 10 && payload.length <= 120 ? payload : null;
}

/** Hours elapsed since an ISO timestamp (null when unknown). */
export function hoursSince(iso: string | null | undefined, now: number = Date.now()): number | null {
  if (!iso) return null;
  const t = new Date(iso).getTime();
  if (Number.isNaN(t)) return null;
  return Math.max(0, (now - t) / 3_600_000);
}

/** "12 h" / "2 j 4 h" style label parts for a duration in hours. */
export function splitHours(hours: number | null | undefined): { days: number; hours: number } | null {
  if (hours === null || hours === undefined || !Number.isFinite(hours)) return null;
  const total = Math.max(0, Math.round(hours));
  return { days: Math.floor(total / 24), hours: total % 24 };
}

/** clean_rate from the API (0..1 or 0..100) → integer percentage. */
export function cleanRatePercent(rate: number | null | undefined): number {
  if (rate === null || rate === undefined || !Number.isFinite(rate)) return 0;
  const pct = rate <= 1 ? rate * 100 : rate;
  return Math.round(Math.min(100, Math.max(0, pct)));
}

/** Sessions waiting for the supervisor (remitted + discrepancy). */
export function sessionsToCount(totals: Pick<CashStatsTotals, 'sessions_remitted' | 'sessions_discrepancy'>): number {
  return (totals.sessions_remitted || 0) + (totals.sessions_discrepancy || 0);
}

/** Bar width (%) of a value against the max of its series. */
export function barPercent(value: number, max: number): number {
  if (!max || max <= 0 || !Number.isFinite(value)) return 0;
  return Math.round(Math.min(100, Math.max(0, (Math.abs(value) / max) * 100)));
}

/** Local YYYY-MM-DD (date inputs, report filters). */
export function isoDay(d: Date): string {
  const p = (n: number) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}

/**
 * Clean-rate KPI: null ("—") when no drawer is booked in the period — the
 * API then returns 0.0, which would wrongly read as "0 % clean".
 */
export function cleanRateDisplay(rate: number | null | undefined, sessionsBooked: number): number | null {
  if (!sessionsBooked || sessionsBooked <= 0) return null;
  return cleanRatePercent(rate);
}

/**
 * Cheque fields of a count: only for a counter drawer that actually holds
 * cheques. Cheques are no longer accepted for new payments (2026-12-21,
 * payment method `check` deactivated) — historical drawers may still have some.
 */
export function expectsChecks(session: { kind: string; check_count: number; expected_check: number }): boolean {
  return session.kind === 'counter' && (session.check_count > 0 || session.expected_check > 0);
}
