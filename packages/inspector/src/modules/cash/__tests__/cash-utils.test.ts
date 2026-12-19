/**
 * Field cash helpers (phase E) — same rules as the web (treasury/utils/cash).
 */
import {
  billetageTotal,
  emptyBilletage,
  parseCashQr,
  parseDenominations,
  parsePieces,
  setPieces,
  variance,
} from '../services/cash-utils';

describe('field cash utils', () => {
  it('parses denominations: positive integers, unique, descending', () => {
    expect(parseDenominations({ notes: [500, 10000, '2000', 500, 0], coins: [1, 25, -5] })).toEqual({
      notes: [10000, 2000, 500],
      coins: [25, 1],
    });
    expect(parseDenominations(undefined)).toEqual({ notes: [], coins: [] });
  });

  it('totals notes and coins separately (500 note + 500 coin)', () => {
    let b = setPieces(emptyBilletage(), 'notes', 500, 2);
    b = setPieces(b, 'coins', 500, 3);
    b = setPieces(b, 'notes', 10000, 1);
    expect(billetageTotal(b)).toBe(12500);
    b = setPieces(b, 'notes', 10000, 0);
    expect(b.notes).toEqual({ '500': 2 });
  });

  it('accepts only non-negative integer piece counts', () => {
    expect(parsePieces('4')).toBe(4);
    expect(parsePieces('-4')).toBe(0);
    expect(parsePieces('2,5')).toBe(0);
  });

  it('signs the variance counted − expected', () => {
    expect(variance(100, 100).state).toBe('exact');
    expect(variance(90, 100)).toEqual({ amount: -10, state: 'short' });
    expect(variance(125, 100)).toEqual({ amount: 25, state: 'over' });
  });

  it('accepts only a remittance QR', () => {
    expect(parseCashQr('facilcash|CS-1|0123456789abcdef\n')).toBe('FACILCASH|CS-1|0123456789abcdef');
    expect(parseCashQr('FACILPAY|X|abc')).toBeNull();
    expect(parseCashQr(null)).toBeNull();
  });
});
