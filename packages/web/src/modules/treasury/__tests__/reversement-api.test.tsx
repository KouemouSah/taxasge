/**
 * Reversement data layer (F3): summary KPIs in one call, batch filters
 * passed to the API, server pagination of the lines of a batch.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';
import type { ReactNode } from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

jest.mock('next-intl', () => ({
  useTranslations: () => (key: string) => key,
  useLocale: () => 'fr',
}));
jest.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: jest.fn() }) }));

const get = jest.fn<(url: string, config?: { params?: Record<string, unknown> }) => Promise<{ data: unknown }>>();
jest.mock('@/core/api/client', () => ({ __esModule: true, default: { get: (...a: unknown[]) => (get as (...x: unknown[]) => unknown)(...a) } }));

// eslint-disable-next-line @typescript-eslint/no-var-requires
const hooks = require('../hooks/useReversements');

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const line = (i: number) => ({
  id: `l-${i}`,
  share_kind: 'payment',
  line_type: 'share',
  amount: 100,
  held_at: null,
  payment_reference: `PAY-${i}`,
  payment_method: 'cash',
  receipt_number: null,
  request_reference: null,
  workflow_code: null,
});

beforeEach(() => {
  get.mockReset();
});

describe('summary', () => {
  it('reads every KPI from GET /summary in a single call', async () => {
    const summary = {
      by_status: {
        draft: { count: 1, amount: 10 },
        submitted: { count: 2, amount: 20 },
        approved: { count: 3, amount: 30 },
        executed: { count: 4, amount: 40 },
        confirmed: { count: 0, amount: 0 },
        cancelled: { count: 0, amount: 0 },
      },
      overdue: 2,
    };
    get.mockResolvedValue({ data: summary });
    const { result } = renderHook(() => hooks.useReversementSummary(), { wrapper });
    await waitFor(() => expect(result.current.data).toEqual(summary));
    expect(get).toHaveBeenCalledTimes(1);
    expect(get.mock.calls[0][0]).toBe('/treasury/reversements/summary');
  });
});

describe('batch filters', () => {
  it('passes status, beneficiary, trimmed q and offset; omits empty filters', async () => {
    get.mockResolvedValue({ data: { total: 0, items: [] } });
    type Props = { f: { status: string | null; beneficiary: string | null; q: string }; page: number };
    const initialProps: Props = { f: { status: 'approved', beneficiary: 'AYUNTAMIENTO', q: ' REV-2026 ' }, page: 3 };
    const { rerender } = renderHook(({ f, page }: Props) => hooks.useReversementBatches(f, page, 25), {
      wrapper,
      initialProps,
    });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(get.mock.calls[0][0]).toBe('/treasury/reversements/batches');
    expect(get.mock.calls[0][1]?.params).toEqual({
      status: 'approved',
      beneficiary: 'AYUNTAMIENTO',
      q: 'REV-2026',
      limit: 25,
      offset: 50,
    });
    rerender({ f: { status: null, beneficiary: null, q: '   ' }, page: 1 });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2));
    expect(get.mock.calls[1][1]?.params).toEqual({ limit: 25, offset: 0 });
  });

  it('debounces the search box', async () => {
    jest.useFakeTimers();
    const { result, rerender } = renderHook(({ v }: { v: string }) => hooks.useDebouncedValue(v, 300), {
      initialProps: { v: 'a' },
    });
    rerender({ v: 'ab' });
    expect(result.current).toBe('a');
    act(() => {
      jest.advanceTimersByTime(300);
    });
    expect(result.current).toBe('ab');
    jest.useRealTimers();
  });
});

describe('lines server pagination', () => {
  const detail = { id: 'b-1', lines: Array.from({ length: 100 }, (_, i) => line(i)), lines_total: 230 };

  it('page 1 and 2 come from the embedded lines (no request)', () => {
    const { result } = renderHook(() => hooks.useReversementLines(detail, 2, 50), { wrapper });
    expect(result.current.items.map((l: { id: string }) => l.id)[0]).toBe('l-50');
    expect(result.current.total).toBe(230);
    expect(get).not.toHaveBeenCalled();
  });

  it('page 3 is read from GET /batches/{id}/lines with limit/offset', async () => {
    get.mockResolvedValue({ data: { total: 230, items: [line(100), line(101)] } });
    const { result } = renderHook(() => hooks.useReversementLines(detail, 3, 50), { wrapper });
    await waitFor(() => expect(result.current.items).toHaveLength(2));
    expect(get.mock.calls[0][0]).toBe('/treasury/reversements/batches/b-1/lines');
    expect(get.mock.calls[0][1]?.params).toEqual({ limit: 50, offset: 100 });
    expect(result.current.total).toBe(230);
  });

  it('a small batch never calls /lines', () => {
    const small = { id: 'b-2', lines: [line(1)], lines_total: 1 };
    const { result } = renderHook(() => hooks.useReversementLines(small, 1, 50), { wrapper });
    expect(result.current.items).toHaveLength(1);
    expect(get).not.toHaveBeenCalled();
  });
});

describe('proof', () => {
  it('opens the tab synchronously, cuts the opener, then points it at the signed URL', async () => {
    const win = { opener: {} as unknown, location: { href: '' }, close: jest.fn() };
    const open = jest.spyOn(window, 'open').mockReturnValue(win as unknown as Window);
    get.mockResolvedValue({ data: { url: 'https://storage.example/proof.pdf', expires_in: 900 } });
    const { result } = renderHook(() => hooks.useReversementDocuments(), { wrapper });
    act(() => result.current.openProof.mutate('b-1'));
    expect(open).toHaveBeenCalledWith('', '_blank');
    expect(win.opener).toBeNull();
    await waitFor(() => expect(win.location.href).toBe('https://storage.example/proof.pdf'));
    open.mockRestore();
  });

  it('closes the tab when the URL cannot be obtained', async () => {
    const win = { opener: {} as unknown, location: { href: '' }, close: jest.fn() };
    const open = jest.spyOn(window, 'open').mockReturnValue(win as unknown as Window);
    get.mockRejectedValue({ isAxiosError: true, message: 'x', response: { status: 503, data: { detail: 'STORAGE_UNAVAILABLE' } } });
    const { result } = renderHook(() => hooks.useReversementDocuments(), { wrapper });
    act(() => result.current.openProof.mutate('b-1'));
    await waitFor(() => expect(win.close).toHaveBeenCalled());
    expect(win.location.href).toBe('');
    open.mockRestore();
  });
});
