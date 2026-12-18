/**
 * Counter queue helpers + lease hook (phase D).
 */
import { describe, it, expect, jest, beforeEach, afterEach } from '@jest/globals';
import { act, renderHook } from '@testing-library/react';
import {
  LEASE_RENEW_THRESHOLD_MS,
  errorDetail,
  errorStatus,
  formatCountdown,
  hoursSince,
  leaseRemainingMs,
  parseScanInput,
  shouldRenewLease,
} from '../utils/queue';
import { useLeaseTimer } from '../hooks/useCounterQueue';

jest.mock('next-intl', () => ({ useTranslations: () => (key: string) => key }));
jest.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: jest.fn() }) }));
jest.mock('@/core/api/client', () => ({ __esModule: true, default: { get: jest.fn(), post: jest.fn() } }));

describe('parseScanInput', () => {
  it('recognises a slip QR and keeps the signed payload whole', () => {
    expect(parseScanInput('FACILPAY|PAY-2026-000123|abcdef0123456789abcdef01\r\n')).toEqual({
      kind: 'qr',
      query: 'FACILPAY|PAY-2026-000123|abcdef0123456789abcdef01',
    });
  });

  it('normalises a lower-case prefix sent by a scanner with another keyboard layout', () => {
    expect(parseScanInput('facilpay|PAY-1|tok').query).toBe('FACILPAY|PAY-1|tok');
  });

  it('treats anything else as a reference, trimmed, case preserved', () => {
    expect(parseScanInput('  PAY-2026-000123\t')).toEqual({ kind: 'reference', query: 'PAY-2026-000123' });
    expect(parseScanInput('lot-abc').query).toBe('lot-abc');
  });

  it('reports empty input', () => {
    expect(parseScanInput('   \r\n')).toEqual({ kind: 'empty', query: '' });
    expect(parseScanInput(null).kind).toBe('empty');
  });
});

describe('lease timing', () => {
  const now = Date.parse('2026-12-18T10:00:00Z');

  it('computes the remaining time and clamps at zero', () => {
    expect(leaseRemainingMs('2026-12-18T10:15:00Z', now)).toBe(15 * 60 * 1000);
    expect(leaseRemainingMs('2026-12-18T09:59:00Z', now)).toBe(0);
    expect(leaseRemainingMs(null, now)).toBe(0);
    expect(leaseRemainingMs('not a date', now)).toBe(0);
  });

  it('renews only a live lease close to expiry', () => {
    expect(shouldRenewLease(LEASE_RENEW_THRESHOLD_MS - 1)).toBe(true);
    expect(shouldRenewLease(LEASE_RENEW_THRESHOLD_MS + 1)).toBe(false);
    expect(shouldRenewLease(0)).toBe(false);
  });

  it('formats a countdown', () => {
    expect(formatCountdown(14 * 60 * 1000 + 5 * 1000)).toBe('14:05');
    expect(formatCountdown(0)).toBe('00:00');
    expect(formatCountdown(500)).toBe('00:01');
  });

  it('computes waiting hours', () => {
    expect(hoursSince('2026-12-18T08:00:00Z', now)).toBe(2);
    expect(hoursSince(null, now)).toBeNull();
  });
});

describe('API error helpers', () => {
  it('reads status and detail from axios-style errors', () => {
    const err = { response: { status: 409, data: { detail: 'held by another agent' } } };
    expect(errorStatus(err)).toBe(409);
    expect(errorDetail(err)).toBe('held by another agent');
    expect(errorDetail({ response: { data: { detail: { message: 'm' } } } })).toBe('m');
    expect(errorStatus(new Error('x'))).toBeNull();
    expect(errorDetail(null)).toBeNull();
  });
});

describe('useLeaseTimer', () => {
  beforeEach(() => {
    jest.useFakeTimers();
    jest.setSystemTime(Date.parse('2026-12-18T10:00:00Z'));
  });
  afterEach(() => {
    jest.useRealTimers();
  });

  it('counts down and renews once when under the threshold', () => {
    const onRenew = jest.fn();
    const { result, rerender } = renderHook(
      ({ expiresAt }) => useLeaseTimer({ expiresAt, onRenew }),
      { initialProps: { expiresAt: '2026-12-18T10:03:00Z' } },
    );
    expect(result.current).toBe(3 * 60 * 1000);
    expect(onRenew).not.toHaveBeenCalled();

    act(() => {
      jest.advanceTimersByTime(61 * 1000);
    });
    expect(onRenew).toHaveBeenCalledTimes(1);

    act(() => {
      jest.advanceTimersByTime(10 * 1000);
    });
    expect(onRenew).toHaveBeenCalledTimes(1);

    // A renewed lease re-arms the timer.
    rerender({ expiresAt: '2026-12-18T10:16:11Z' });
    expect(result.current).toBeGreaterThan(LEASE_RENEW_THRESHOLD_MS);
  });

  it('does not renew while the tab is hidden', () => {
    const onRenew = jest.fn();
    const spy = jest.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    renderHook(() => useLeaseTimer({ expiresAt: '2026-12-18T10:01:00Z', onRenew }));
    act(() => {
      jest.advanceTimersByTime(5 * 1000);
    });
    expect(onRenew).not.toHaveBeenCalled();
    spy.mockRestore();
  });

  it('stays idle without a lease', () => {
    const onRenew = jest.fn();
    const { result } = renderHook(() => useLeaseTimer({ expiresAt: null, onRenew }));
    expect(result.current).toBe(0);
    expect(onRenew).not.toHaveBeenCalled();
  });
});
