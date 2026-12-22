/**
 * Bank deposit / reconciliation data layer (F4): URLs, query params,
 * JSON bodies, multipart uploads, blob errors and error-code translation.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';
import type { ReactNode } from 'react';
import { act, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

jest.mock('next-intl', () => ({
  useTranslations: () => (key: string) => key,
  useLocale: () => 'fr',
}));
const toast = jest.fn();
jest.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast }) }));

type Call = (url: string, body?: unknown, config?: Record<string, unknown>) => Promise<unknown>;
const get = jest.fn<(url: string, config?: { params?: Record<string, unknown>; responseType?: string }) => Promise<unknown>>();
const post = jest.fn<Call>();
jest.mock('@/core/api/client', () => ({
  __esModule: true,
  default: {
    get: (...a: unknown[]) => (get as (...x: unknown[]) => unknown)(...a),
    post: (...a: unknown[]) => (post as (...x: unknown[]) => unknown)(...a),
  },
}));

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { bankApi } = require('../services/bankApi');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const hooks = require('../hooks/useBank');

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  get.mockReset();
  post.mockReset();
  toast.mockReset();
});

describe('deposits', () => {
  it('list: omits empty filters, trims and caps the search, pages by offset', async () => {
    get.mockResolvedValue({ data: { total: 0, items: [] } });
    await bankApi.listDeposits({ status: 'in_transit', q: '  DEP-2026 ', limit: 25, offset: 50 });
    expect(get).toHaveBeenLastCalledWith('/treasury/bank/deposits', {
      params: { status: 'in_transit', q: 'DEP-2026', limit: 25, offset: 50 },
    });
    await bankApi.listDeposits({ status: null, q: '   ', limit: 25, offset: 0 });
    expect(get).toHaveBeenLastCalledWith('/treasury/bank/deposits', { params: { limit: 25, offset: 0 } });
    await bankApi.listDeposits({ status: null, q: 'x'.repeat(80), limit: 25, offset: 0 });
    expect((get.mock.calls[2][1]?.params as { q: string }).q).toHaveLength(60);
  });

  it('hook pages: page 3 → offset 50 with the filters', async () => {
    get.mockResolvedValue({ data: { total: 0, items: [] } });
    renderHook(() => hooks.useDeposits({ status: 'prepared', q: ' REF ' }, 3, 25), { wrapper });
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1));
    expect(get.mock.calls[0][1]?.params).toEqual({ status: 'prepared', q: 'REF', limit: 25, offset: 50 });
  });

  it('accounts are read for the selected entity', async () => {
    get.mockResolvedValue({ data: { items: [] } });
    await bankApi.getDepositAccounts('AYUNTAMIENTO');
    expect(get).toHaveBeenCalledWith('/treasury/bank/deposits/accounts', { params: { entity: 'AYUNTAMIENTO' } });
  });

  it('carriers are read for the selected entity', async () => {
    get.mockResolvedValue({ data: { items: [{ id: 'u1', full_name: 'Agent' }] } });
    expect(await bankApi.getDepositCarriers('AYUNTAMIENTO')).toEqual([{ id: 'u1', full_name: 'Agent' }]);
    expect(get).toHaveBeenCalledWith('/treasury/bank/deposits/carriers', { params: { entity: 'AYUNTAMIENTO' } });
  });

  it('create posts the JSON contract', async () => {
    post.mockResolvedValue({ data: { id: 'd-1' } });
    await bankApi.createDeposit({ session_ids: ['s1', 's2'], destination_account_id: 'a1', notes: null });
    expect(post).toHaveBeenCalledWith('/treasury/bank/deposits', {
      session_ids: ['s1', 's2'],
      destination_account_id: 'a1',
      notes: null,
    });
  });

  it('send is multipart with slip_number, slip_date and the scan', async () => {
    post.mockResolvedValue({ data: { id: 'd-1', status: 'in_transit', matched: false } });
    const slip = new File(['%PDF-1.4'], 'slip.pdf', { type: 'application/pdf' });
    await bankApi.sendDeposit('d/1', { slip_number: 'BOR-001', slip_date: '2026-12-21', slip });
    const [url, body, config] = post.mock.calls[0];
    expect(url).toBe('/treasury/bank/deposits/d%2F1/send');
    expect(config).toEqual({ headers: { 'Content-Type': 'multipart/form-data' } });
    const form = body as FormData;
    expect(form.get('slip_number')).toBe('BOR-001');
    expect(form.get('slip_date')).toBe('2026-12-21');
    expect((form.get('slip') as File).name).toBe('slip.pdf');
  });

  it('confirm / resolve / cancel bodies', async () => {
    post.mockResolvedValue({ data: {} });
    await bankApi.confirmDeposit('d1', 150000, 'Avis bancaire du jour');
    await bankApi.resolveDeposit('d1', 'Frais de remise acceptés');
    await bankApi.cancelDeposit('d1', 'Banque fermée aujourdhui');
    expect(post.mock.calls.map((c) => [c[0], c[1]])).toEqual([
      ['/treasury/bank/deposits/d1/confirm', { amount: 150000, note: 'Avis bancaire du jour' }],
      ['/treasury/bank/deposits/d1/resolve', { note: 'Frais de remise acceptés' }],
      ['/treasury/bank/deposits/d1/cancel', { note: 'Banque fermée aujourdhui' }],
    ]);
  });

  it('slip PDF: blob with the server file name; a JSON error body keeps its code', async () => {
    get.mockResolvedValueOnce({ data: new Blob(['%PDF']), headers: { 'content-disposition': 'attachment; filename="DEP-1.pdf"' } });
    const file = await bankApi.downloadSlipPdf('d1');
    expect(get).toHaveBeenCalledWith('/treasury/bank/deposits/d1/slip-pdf', { params: undefined, responseType: 'blob' });
    expect(file.fileName).toBe('DEP-1.pdf');
    // jsdom Blobs lack a working text(): give this one the browser behaviour.
    const body = Object.assign(new Blob(['{}']), { text: async () => JSON.stringify({ detail: 'INVALID_STATUS' }) });
    const error = { response: { status: 409, data: body as unknown } };
    get.mockRejectedValueOnce(error);
    await expect(bankApi.downloadSlipPdf('d1')).rejects.toBe(error);
    expect(error.response.data).toEqual({ detail: 'INVALID_STATUS' });
  });

  it('scanned slip opens in a new tab with the opener cut', async () => {
    const win = { opener: {} as unknown, location: { href: '' }, close: jest.fn() };
    const open = jest.spyOn(window, 'open').mockReturnValue(win as unknown as Window);
    get.mockResolvedValue({ data: { url: 'https://storage.example/slip.pdf', expires_in: 900 } });
    const { result } = renderHook(() => hooks.useDepositDocuments(), { wrapper });
    act(() => result.current.openSlip.mutate('d1'));
    expect(open).toHaveBeenCalledWith('', '_blank');
    expect(win.opener).toBeNull();
    await waitFor(() => expect(win.location.href).toBe('https://storage.example/slip.pdf'));
    expect(get).toHaveBeenCalledWith('/treasury/bank/deposits/d1/slip');
    open.mockRestore();
  });

  it('send toast says when the statement already confirmed the deposit', async () => {
    post.mockResolvedValue({ data: { id: 'd1', status: 'confirmed', matched: true } });
    const { result } = renderHook(() => hooks.useSendDeposit(), { wrapper });
    const slip = new File(['%PDF'], 's.pdf', { type: 'application/pdf' });
    await act(async () => {
      await result.current.mutateAsync({ id: 'd1', input: { slip_number: 'BOR', slip_date: '2026-12-21', slip } });
    });
    expect(toast).toHaveBeenCalledWith({ title: 'toast.sentMatched' });
  });
});

describe('reconciliation', () => {
  it('lines: status always sent ("" = every status), optional filters omitted', async () => {
    get.mockResolvedValue({ data: { total: 0, items: [] } });
    await bankApi.listLines({ status: 'unmatched', direction: 'credit', account_id: 'a1', q: ' ref ', limit: 25, offset: 0 });
    expect(get).toHaveBeenLastCalledWith('/treasury/bank/statement-lines', {
      params: { status: 'unmatched', direction: 'credit', account_id: 'a1', q: 'ref', limit: 25, offset: 0 },
    });
    await bankApi.listLines({ status: null, direction: null, account_id: null, q: '', limit: 25, offset: 25 });
    expect(get).toHaveBeenLastCalledWith('/treasury/bank/statement-lines', { params: { status: '', limit: 25, offset: 25 } });
  });

  it('statements list and account filter', async () => {
    get.mockResolvedValue({ data: { total: 0, items: [] } });
    await bankApi.listStatements({ account_id: null, limit: 25, offset: 0 });
    expect(get).toHaveBeenLastCalledWith('/treasury/bank/statements', { params: { limit: 25, offset: 0 } });
    await bankApi.listStatements({ account_id: 'a1', limit: 25, offset: 25 });
    expect(get).toHaveBeenLastCalledWith('/treasury/bank/statements', { params: { account_id: 'a1', limit: 25, offset: 25 } });
  });

  it('import is multipart with the field `file`', async () => {
    post.mockResolvedValue({ data: { statements: [], lines: 0, auto_matched: 0 } });
    const file = new File([':20:STMT'], 'releve.sta', { type: 'text/plain' });
    await bankApi.importStatement(file);
    const [url, body, config] = post.mock.calls[0];
    expect(url).toBe('/treasury/bank/statements/import');
    expect(config).toEqual({ headers: { 'Content-Type': 'multipart/form-data' } });
    expect(((body as FormData).get('file') as File).name).toBe('releve.sta');
  });

  it('candidates, match and status', async () => {
    get.mockResolvedValue({ data: { deposit: [], gateway: [], reversement: [] } });
    post.mockResolvedValue({ data: {} });
    await bankApi.getCandidates('l1');
    await bankApi.matchLine('l1', { match_type: 'deposit', target_id: 'd1', note: 'Bordereau BOR-001' });
    await bankApi.setLineStatus('l1', { status: 'ignored', note: 'Frais bancaires' });
    expect(get).toHaveBeenCalledWith('/treasury/bank/statement-lines/l1/candidates');
    expect(post.mock.calls.map((c) => [c[0], c[1]])).toEqual([
      ['/treasury/bank/statement-lines/l1/match', { match_type: 'deposit', target_id: 'd1', note: 'Bordereau BOR-001' }],
      ['/treasury/bank/statement-lines/l1/status', { status: 'ignored', note: 'Frais bancaires' }],
    ]);
  });

  it('summary and accounts', async () => {
    get.mockResolvedValueOnce({ data: { unmatched: 3, can_import: true } }).mockResolvedValueOnce({ data: { items: [{ id: 'a1' }] } });
    expect(await bankApi.getReconciliationSummary()).toEqual({ unmatched: 3, can_import: true });
    expect(await bankApi.getBankAccounts()).toEqual([{ id: 'a1' }]);
    expect(get.mock.calls.map((c) => c[0])).toEqual(['/treasury/bank/reconciliation/summary', '/treasury/bank/accounts']);
  });
});

describe('useBankErrorMessage', () => {
  const axiosError = (status: number, detail: unknown) => ({
    isAxiosError: true,
    message: 'Request failed',
    response: { status, data: { detail } },
  });

  it('translates stable and parser codes', () => {
    const { result } = renderHook(() => hooks.useBankErrorMessage());
    expect(result.current(axiosError(409, 'FOUR_EYES'))).toBe('errors.codes.FOUR_EYES');
    expect(result.current(axiosError(409, 'SESSION_ALREADY_IN_DEPOSIT'))).toBe('errors.codes.SESSION_ALREADY_IN_DEPOSIT');
    expect(result.current(axiosError(422, 'STATEMENT_MALFORMED_61'))).toBe('errors.codes.STATEMENT_MALFORMED');
    expect(result.current(axiosError(422, 'INVALID_SLIP_DATE'))).toBe('errors.codes.INVALID_SLIP_DATE');
  });

  it('falls back to forbidden, network, then the raw text', () => {
    const { result } = renderHook(() => hooks.useBankErrorMessage());
    expect(result.current(axiosError(403, 'Permission denied'))).toBe('errors.forbidden');
    expect(result.current({ isAxiosError: true, message: 'Network Error' })).toBe('errors.network');
    expect(result.current(axiosError(500, 'Boom'))).toBe('Boom');
  });
});
