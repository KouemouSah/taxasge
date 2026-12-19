/**
 * Field cash helpers (phase E) — billetage, variance, remittance QR.
 * Mirrors packages/web/src/modules/treasury/utils/cash.ts (same rules,
 * same tests) so the tablet and the web count identically.
 */

export interface CashDenominations {
  notes: number[];
  coins: number[];
}

/** Pieces per denomination; keys are the XAF face value as a string. */
export interface Billetage {
  notes: Record<string, number>;
  coins: Record<string, number>;
}

export const CASH_QR_PREFIX = 'FACILCASH|';

function cleanList(raw: unknown): number[] {
  if (!Array.isArray(raw)) return [];
  const out = new Set<number>();
  for (const v of raw) {
    const n = typeof v === 'string' ? Number(v) : v;
    if (typeof n === 'number' && Number.isInteger(n) && n > 0) out.add(n);
  }
  return [...out].sort((a, b) => b - a);
}

/** Denominations from the API rule; malformed → empty lists. */
export function parseDenominations(raw: unknown): CashDenominations {
  if (!raw || typeof raw !== 'object') return { notes: [], coins: [] };
  const r = raw as Record<string, unknown>;
  return { notes: cleanList(r.notes), coins: cleanList(r.coins) };
}

export function emptyBilletage(): Billetage {
  return { notes: {}, coins: {} };
}

/** Piece count typed by the user: non-negative integer, else 0. */
export function parsePieces(value: string): number {
  const v = value.trim();
  return /^\d{1,7}$/.test(v) ? Number(v) : 0;
}

export function setPieces(b: Billetage, kind: 'notes' | 'coins', denom: number, pieces: number): Billetage {
  const next = { ...b[kind] };
  if (pieces > 0) next[String(denom)] = pieces;
  else delete next[String(denom)];
  return { ...b, [kind]: next };
}

export function billetageTotal(b: Billetage | null | undefined): number {
  if (!b) return 0;
  let total = 0;
  for (const kind of ['notes', 'coins'] as const) {
    for (const [d, n] of Object.entries(b[kind] ?? {})) total += Number(d) * (n || 0);
  }
  return total;
}

export function variance(counted: number, expected: number): { amount: number; state: 'exact' | 'over' | 'short' } {
  const amount = Math.round((counted - expected) * 100) / 100;
  return { amount, state: amount === 0 ? 'exact' : amount > 0 ? 'over' : 'short' };
}

/** Scanned remittance QR → payload for POST remittances/lookup, or null. */
export function parseCashQr(raw: string | null | undefined): string | null {
  if (!raw) return null;
  const v = raw.replace(/[\r\n\t]/g, '').trim();
  if (v.length < 10 || v.length > 120) return null;
  if (!v.toUpperCase().startsWith(CASH_QR_PREFIX)) return null;
  return CASH_QR_PREFIX + v.slice(CASH_QR_PREFIX.length);
}
