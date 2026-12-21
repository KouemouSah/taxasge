/**
 * Reversement components (F3): actions follow `permissions` only, the four
 * eyes explanation, the MOCK badge, execute form validation and the
 * translation of API error codes.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';
import { fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';

jest.mock('next-intl', () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    values ? `${key}:${JSON.stringify(values)}` : key,
  useLocale: () => 'fr',
}));
jest.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: jest.fn() }) }));
jest.mock('@/core/api/client', () => ({ __esModule: true, default: { get: jest.fn(), post: jest.fn() } }));

const executeMutate = jest.fn();
jest.mock('../hooks/useReversements', () => {
  const actual = jest.requireActual('../hooks/useReversements') as Record<string, unknown>;
  return {
    ...actual,
    useExecuteBatch: () => ({ mutate: executeMutate, isPending: false }),
    useReversementSourceAccounts: () => ({
      data: [{ id: 'acc-1', bank_code: 'BANGE', label: 'Tesoro', account_number_masked: 'MOCK-TES-1', is_mock: true }],
      isLoading: false,
      error: null,
    }),
  };
});

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { BatchActions } = require('../components/ReversementBatchSheet');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { MockAccountBadge, ReversementStatusBadge } = require('../components/ReversementBadges');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { ReversementExecuteDialog } = require('../components/ReversementExecuteDialog');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { useReversementErrorMessage } = require('../hooks/useReversements');

jest.setTimeout(120_000);

beforeEach(() => {
  jest.clearAllMocks();
});

describe('BatchActions', () => {
  it('shows only the actions the API allows', () => {
    render(<BatchActions detail={{ status: 'draft', permissions: ['refresh', 'submit', 'cancel'] }} canApprove onAction={jest.fn()} />);
    expect(screen.getByRole('button', { name: /actions.submit/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /actions.refresh/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /actions.cancel/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /actions.approve/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /actions.execute/ })).toBeNull();
  });

  it('never renders transfer_order as an action button', () => {
    render(<BatchActions detail={{ status: 'executed', permissions: ['transfer_order'] }} canApprove={false} onAction={jest.fn()} />);
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.getByText('detail.noAction')).toBeTruthy();
  });

  it('read-only supervisor sees confirm only', () => {
    const onAction = jest.fn();
    render(<BatchActions detail={{ status: 'executed', permissions: ['confirm'] }} canApprove={false} onAction={onAction} />);
    fireEvent.click(screen.getByRole('button', { name: /actions.confirm/ }));
    expect(onAction).toHaveBeenCalledWith('confirm');
    expect(screen.getAllByRole('button')).toHaveLength(1);
  });

  it('explains four eyes to an approver who prepared the batch', () => {
    render(<BatchActions detail={{ status: 'submitted', permissions: ['cancel'] }} canApprove onAction={jest.fn()} />);
    expect(screen.getByRole('note').textContent).toContain('detail.fourEyesApprove');
  });

  it('no four-eyes note when the approver may decide', () => {
    render(<BatchActions detail={{ status: 'submitted', permissions: ['approve', 'return', 'cancel'] }} canApprove onAction={jest.fn()} />);
    expect(screen.queryByRole('note')).toBeNull();
    expect(screen.getByRole('button', { name: /actions.approve/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /actions.return/ })).toBeTruthy();
  });
});

describe('badges', () => {
  it('MOCK badge only on fictitious accounts', () => {
    const { rerender } = render(<MockAccountBadge masked="MOCK-AYTO-0001" />);
    expect(screen.getByTestId('mock-account-badge').textContent).toContain('account.mock');
    rerender(<MockAccountBadge masked="•••• 1234" isMock={false} />);
    expect(screen.queryByTestId('mock-account-badge')).toBeNull();
    rerender(<MockAccountBadge masked="•••• 1234" isMock />);
    expect(screen.getByTestId('mock-account-badge')).toBeTruthy();
  });
  it('status badge is translated', () => {
    render(<ReversementStatusBadge status="approved" />);
    expect(screen.getByText('status.approved')).toBeTruthy();
  });
});

describe('ReversementExecuteDialog', () => {
  const batch = {
    id: 'b-1',
    reference: 'REV-202611-AYTO-ABC123',
    total_amount: 150000,
    currency: 'XAF',
    beneficiary_name: 'Ayuntamiento',
    period_end: '2026-11-30',
    debtor_entity_code: 'TESORO',
  };

  it('refuses an empty form and does not call the API', async () => {
    render(<ReversementExecuteDialog batch={batch} onClose={jest.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'execute.submit' }));
    await waitFor(() => expect(screen.getByText(/execute.referenceMin/)).toBeTruthy());
    expect(screen.getByText('errors.codes.PROOF_REQUIRED')).toBeTruthy();
    expect(executeMutate).not.toHaveBeenCalled();
  });

  it('refuses a proof of a forbidden type', async () => {
    const { container } = render(<ReversementExecuteDialog batch={batch} onClose={jest.fn()} />);
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    expect(input ?? container).toBeTruthy();
    const bad = new File(['x'], 'proof.docx', { type: 'application/msword' });
    fireEvent.change(input, { target: { files: [bad] } });
    fireEvent.click(screen.getByRole('button', { name: 'execute.submit' }));
    await waitFor(() => expect(screen.getByText('errors.codes.PROOF_TYPE_NOT_ALLOWED')).toBeTruthy());
    expect(executeMutate).not.toHaveBeenCalled();
  });

  it('submits a valid execution as multipart input', async () => {
    const today = new Date();
    const iso = `${today.getFullYear()}-${String(today.getMonth() + 1).padStart(2, '0')}-${String(today.getDate()).padStart(2, '0')}`;
    const recent = { ...batch, period_end: iso };
    render(<ReversementExecuteDialog batch={recent} onClose={jest.fn()} />);
    fireEvent.change(screen.getByLabelText('execute.reference'), { target: { value: 'VIR-2026-0001' } });
    fireEvent.change(screen.getByLabelText('execute.valueDate'), { target: { value: iso } });
    const proof = new File(['%PDF-1.4'], 'proof.pdf', { type: 'application/pdf' });
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, { target: { files: [proof] } });
    fireEvent.click(screen.getByRole('button', { name: 'execute.submit' }));
    await waitFor(() => expect(executeMutate).toHaveBeenCalled());
    const [vars] = executeMutate.mock.calls[0] as [{ id: string; input: Record<string, unknown> }];
    expect(vars.id).toBe('b-1');
    expect(vars.input).toMatchObject({ transfer_reference: 'VIR-2026-0001', value_date: iso, source_account_id: null });
    expect(vars.input.proof).toBe(proof);
  });
});

describe('useReversementErrorMessage', () => {
  const axiosError = (status: number, detail: unknown) => ({
    isAxiosError: true,
    message: 'Request failed',
    response: { status, data: { detail } },
  });

  it('translates stable codes', () => {
    const { result } = renderHook(() => useReversementErrorMessage());
    expect(result.current(axiosError(409, 'FOUR_EYES'))).toBe('errors.codes.FOUR_EYES');
    expect(result.current(axiosError(409, 'SHARES_CHANGED'))).toBe('errors.codes.SHARES_CHANGED');
    expect(result.current(axiosError(404, 'REVERSEMENT_NOT_FOUND'))).toBe('errors.codes.REVERSEMENT_NOT_FOUND');
  });

  it('falls back to forbidden, network, then the raw text', () => {
    const { result } = renderHook(() => useReversementErrorMessage());
    expect(result.current(axiosError(403, 'Permission denied'))).toBe('errors.forbidden');
    expect(result.current({ isAxiosError: true, message: 'Network Error' })).toBe('errors.network');
    expect(result.current(axiosError(500, 'Boom'))).toBe('Boom');
  });
});
