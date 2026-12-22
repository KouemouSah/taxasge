/**
 * Cash module helpers (phase E): billetage, variance, remittance QR, stats.
 */
import { describe, it, expect } from '@jest/globals';
import {
  barPercent,
  billetagePayload,
  billetagePieces,
  billetageTotal,
  cleanRateDisplay,
  cleanRatePercent,
  emptyBilletage,
  expectsChecks,
  hoursSince,
  isoDay,
  parseCashQr,
  parseDenominations,
  parsePieces,
  sessionsToCount,
  setPieces,
  splitHours,
  variance,
  withinTolerance,
} from '../utils/cash';

describe('parseDenominations', () => {
  it('keeps positive integers, unique, sorted descending', () => {
    expect(parseDenominations({ notes: [500, 10000, '2000', 500, -1, 1.5], coins: [1, 500, 25] })).toEqual({
      notes: [10000, 2000, 500],
      coins: [500, 25, 1],
    });
  });
  it('returns empty lists for a malformed rule', () => {
    expect(parseDenominations(null)).toEqual({ notes: [], coins: [] });
    expect(parseDenominations({ notes: 'x' })).toEqual({ notes: [], coins: [] });
  });
});

describe('billetage arithmetic', () => {
  it('totals notes and coins separately (500 exists as both)', () => {
    let b = emptyBilletage();
    b = setPieces(b, 'notes', 10000, 3);
    b = setPieces(b, 'notes', 500, 2);
    b = setPieces(b, 'coins', 500, 4);
    b = setPieces(b, 'coins', 25, 1);
    expect(billetageTotal(b)).toBe(30000 + 1000 + 2000 + 25);
    expect(billetagePieces(b)).toBe(10);
  });
  it('removes a denomination set to zero and keeps only filled ones in the payload', () => {
    let b = setPieces(emptyBilletage(), 'notes', 1000, 2);
    b = setPieces(b, 'notes', 1000, 0);
    b = setPieces(b, 'coins', 100, 5);
    expect(billetagePayload(b)).toEqual({ notes: {}, coins: { '100': 5 } });
  });
  it('accepts only non-negative integer piece counts', () => {
    expect(parsePieces('12')).toBe(12);
    expect(parsePieces(' 7 ')).toBe(7);
    expect(parsePieces('-3')).toBe(0);
    expect(parsePieces('1.5')).toBe(0);
    expect(parsePieces('abc')).toBe(0);
    expect(parsePieces('')).toBe(0);
  });
  it('is zero for an empty or missing billetage', () => {
    expect(billetageTotal(null)).toBe(0);
    expect(billetageTotal(emptyBilletage())).toBe(0);
  });
});

describe('variance', () => {
  it('signs the gap counted − expected', () => {
    expect(variance(10000, 10000)).toEqual({ amount: 0, state: 'exact' });
    expect(variance(9500, 10000)).toEqual({ amount: -500, state: 'short' });
    expect(variance(10025, 10000)).toEqual({ amount: 25, state: 'over' });
  });
  it('applies the absolute tolerance (default 0)', () => {
    expect(withinTolerance(0)).toBe(true);
    expect(withinTolerance(-1)).toBe(false);
    expect(withinTolerance(-100, 100)).toBe(true);
    expect(withinTolerance(101, 100)).toBe(false);
    expect(withinTolerance(5, -10)).toBe(false);
  });
});

describe('parseCashQr', () => {
  it('normalises scanner input and keeps the signed payload whole', () => {
    expect(parseCashQr('facilcash|CS-2026-000123|abcdef0123456789abcdef01\r\n')).toBe(
      'FACILCASH|CS-2026-000123|abcdef0123456789abcdef01',
    );
  });
  it('rejects anything else (payment slip QR, empty, too long)', () => {
    expect(parseCashQr('FACILPAY|PAY-1|abc')).toBeNull();
    expect(parseCashQr('')).toBeNull();
    expect(parseCashQr(`FACILCASH|${'x'.repeat(200)}`)).toBeNull();
  });
});

describe('stats formatting', () => {
  it('converts the clean rate to an integer percentage', () => {
    expect(cleanRatePercent(0.875)).toBe(88);
    expect(cleanRatePercent(92.4)).toBe(92);
    expect(cleanRatePercent(null)).toBe(0);
    expect(cleanRatePercent(150)).toBe(100);
  });
  it('shows no clean rate when no drawer is booked (API sends 0.0)', () => {
    expect(cleanRateDisplay(0, 0)).toBeNull();
    expect(cleanRateDisplay(0, 4)).toBe(0);
    expect(cleanRateDisplay(0.75, 4)).toBe(75);
  });
  it('splits hours into days + hours', () => {
    expect(splitHours(50)).toEqual({ days: 2, hours: 2 });
    expect(splitHours(0.4)).toEqual({ days: 0, hours: 0 });
    expect(splitHours(null)).toBeNull();
  });
  it('counts drawers waiting for the supervisor', () => {
    expect(sessionsToCount({ sessions_remitted: 3, sessions_discrepancy: 2 })).toBe(5);
  });
  it('scales bars against the series max', () => {
    expect(barPercent(50, 200)).toBe(25);
    expect(barPercent(-50, 100)).toBe(50);
    expect(barPercent(10, 0)).toBe(0);
    expect(barPercent(500, 100)).toBe(100);
  });
  it('computes hours since a timestamp and formats local days', () => {
    const now = new Date('2026-12-19T12:00:00Z').getTime();
    expect(hoursSince('2026-12-18T12:00:00Z', now)).toBe(24);
    expect(hoursSince(null, now)).toBeNull();
    expect(hoursSince('nope', now)).toBeNull();
    expect(isoDay(new Date(2026, 0, 5))).toBe('2026-01-05');
  });
});

describe('expectsChecks (cheques no longer accepted, 2026-12-21)', () => {
  it('only a counter drawer that holds cheques shows the cheque fields', () => {
    expect(expectsChecks({ kind: 'counter', check_count: 0, expected_check: 0 })).toBe(false);
    expect(expectsChecks({ kind: 'counter', check_count: 2, expected_check: 5000 })).toBe(true);
    expect(expectsChecks({ kind: 'counter', check_count: 0, expected_check: 5000 })).toBe(true);
    expect(expectsChecks({ kind: 'field', check_count: 1, expected_check: 100 })).toBe(false);
  });
});
