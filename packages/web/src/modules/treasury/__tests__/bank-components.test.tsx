/**
 * Bank deposit / reconciliation components (F4): actions only from
 * `permissions`, single-entity preparation with MOCK accounts refused,
 * send / confirm form validation, statement line actions, import result,
 * and the cheque fields hidden when the drawer holds no cheque.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';

jest.mock('next-intl', () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) => (values ? `${key}:${JSON.stringify(values)}` : key),
  useLocale: () => 'fr',
}));
jest.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: jest.fn() }) }));
jest.mock('@/core/api/client', () => ({ __esModule: true, default: { get: jest.fn(), post: jest.fn() } }));

const createMutate = jest.fn();
const sendMutate = jest.fn();
const confirmMutate = jest.fn();
const matchMutate = jest.fn();
const statusMutate = jest.fn();
const countMutate = jest.fn();
let accounts: unknown[] = [];
let candidates: unknown = { deposit: [], gateway: [], reversement: [] };
let importState: { data?: unknown; isPending: boolean } = { isPending: false };

jest.mock('../hooks/useBank', () => {
  const actual = jest.requireActual('../hooks/useBank') as Record<string, unknown>;
  const m = (fn: jest.Mock) => () => ({ mutate: fn, isPending: false });
  return {
    ...actual,
    useCreateDeposit: m(createMutate),
    useSendDeposit: m(sendMutate),
    useConfirmDeposit: m(confirmMutate),
    useResolveDeposit: () => ({ mutate: jest.fn(), isPending: false }),
    useCancelDeposit: () => ({ mutate: jest.fn(), isPending: false }),
    useMatchLine: m(matchMutate),
    useSetLineStatus: m(statusMutate),
    useDepositAccounts: () => ({ data: accounts, isLoading: false, error: null }),
    useDepositCarriers: () => ({ data: [{ id: 'u-2', full_name: 'Agent Two' }], isLoading: false, error: null }),
    useLineCandidates: () => ({ data: candidates, isLoading: false, error: null, refetch: jest.fn() }),
    useImportStatement: () => ({ mutate: jest.fn(), reset: jest.fn(), ...importState }),
  };
});
jest.mock('../hooks/useCash', () => ({ useCashSupervisorActions: () => ({ count: { mutate: countMutate, isPending: false } }) }));

// eslint-disable-next-line @typescript-eslint/no-var-requires
const { DepositActions } = require('../components/DepositSheet');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { EligiblePanel } = require('../components/DepositsDesk');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { DepositPrepareDialog } = require('../components/DepositPrepareDialog');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { DepositSendDialog, DepositConfirmDialog } = require('../components/DepositActionDialogs');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { StatementLinePanel } = require('../components/StatementLinePanel');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { ImportResult, StatementImportDialog } = require('../components/StatementImportDialog');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { DepositStatusBadge, LineStatusBadge } = require('../components/BankBadges');
// eslint-disable-next-line @typescript-eslint/no-var-requires
const { CashCountForm } = require('../components/CashCountForm');

jest.setTimeout(120_000);

// Radix Checkbox measures itself (absent from jsdom).
class NoopResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
(globalThis as unknown as { ResizeObserver: unknown }).ResizeObserver ??= NoopResizeObserver;

beforeEach(() => {
  jest.clearAllMocks();
  accounts = [];
  candidates = { deposit: [], gateway: [], reversement: [] };
  importState = { isPending: false };
  if (!globalThis.crypto?.randomUUID) {
    Object.defineProperty(globalThis, 'crypto', { value: { randomUUID: () => 'uuid' }, configurable: true });
  }
});

const session = (id: string, amount: number, extra: Record<string, unknown> = {}) => ({
  id,
  session_number: `CS-${id}`,
  entity_code: 'AYUNTAMIENTO',
  kind: 'counter',
  business_date: '2026-12-20',
  booked_at: null,
  is_historical: false,
  counted: true,
  agent_name: 'Agent',
  amount,
  ...extra,
});

describe('DepositActions', () => {
  it('shows only the actions the API allows (slip_pdf is never a button)', () => {
    render(<DepositActions detail={{ permissions: ['send', 'cancel', 'slip_pdf'] }} onAction={jest.fn()} />);
    expect(screen.getByRole('button', { name: /actions.send/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: /actions.cancel/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /actions.confirm_manual/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /actions.resolve/ })).toBeNull();
    expect(screen.getAllByRole('button')).toHaveLength(2);
  });

  it('maps each action to its dialog', () => {
    const onAction = jest.fn();
    render(<DepositActions detail={{ permissions: ['confirm_manual', 'resolve'] }} onAction={onAction} />);
    fireEvent.click(screen.getByRole('button', { name: /actions.confirm_manual/ }));
    fireEvent.click(screen.getByRole('button', { name: /actions.resolve/ }));
    expect(onAction.mock.calls).toEqual([['confirm'], ['resolve']]);
  });

  it('four eyes: a preparer without permission sees no action', () => {
    render(<DepositActions detail={{ permissions: ['slip_pdf'] }} onAction={jest.fn()} />);
    expect(screen.queryAllByRole('button')).toHaveLength(0);
    expect(screen.getByText('detail.noAction')).toBeTruthy();
  });
});

describe('EligiblePanel', () => {
  const groups = [{ entity_code: 'AYUNTAMIENTO', sessions: [session('1', 100)], amount: 100 }];
  it('prepare button only with treasury.prepare_deposit', () => {
    const onPrepare = jest.fn();
    const { rerender } = render(
      <EligiblePanel groups={groups} canPrepare isLoading={false} error={null} onRetry={jest.fn()} onPrepare={onPrepare} />,
    );
    fireEvent.click(screen.getByRole('button', { name: /eligible.prepare/ }));
    expect(onPrepare).toHaveBeenCalledWith(groups[0]);
    rerender(<EligiblePanel groups={groups} canPrepare={false} isLoading={false} error={null} onRetry={jest.fn()} onPrepare={onPrepare} />);
    expect(screen.queryByRole('button', { name: /eligible.prepare/ })).toBeNull();
  });
  it('empty state', () => {
    render(<EligiblePanel groups={[]} canPrepare isLoading={false} error={null} onRetry={jest.fn()} onPrepare={jest.fn()} />);
    expect(screen.getByText('eligible.empty')).toBeTruthy();
  });
});

describe('DepositPrepareDialog', () => {
  const group = { entity_code: 'AYUNTAMIENTO', sessions: [session('1', 100), session('2', 50, { is_historical: true, counted: false })], amount: 150 };
  const mock = { id: 'mock', entity_code: 'AYUNTAMIENTO', bank_code: 'BANGE', label: 'Collecte', account_masked: 'MOCK-AYTO-1', is_mock: true, is_primary_collection: true, usable: false };
  const real = { id: 'real', entity_code: 'AYUNTAMIENTO', bank_code: 'CCEI', label: 'Collecte', account_masked: '•••• 1234', is_mock: false, is_primary_collection: false, usable: true };

  it('lists the sessions of its entity only, all selected, and posts them with a usable account (never the refused MOCK)', async () => {
    accounts = [mock, real];
    render(<DepositPrepareDialog group={group} onClose={jest.fn()} onCreated={jest.fn()} />);
    const list = screen.getByTestId('prepare-sessions');
    expect(within(list).getAllByRole('checkbox')).toHaveLength(2);
    expect(screen.getByText('prepare.mockRefused')).toBeTruthy();
    expect(screen.getByTestId('prepare-total').textContent).toContain('150');
    fireEvent.click(screen.getByRole('button', { name: 'prepare.submit' }));
    await waitFor(() => expect(createMutate).toHaveBeenCalled());
    expect(createMutate.mock.calls[0][0]).toEqual({ session_ids: ['1', '2'], destination_account_id: 'real', carried_by: null, notes: null });
    expect(screen.getByTestId('prepare-carrier').textContent).toContain('prepare.carrierSelf');
  });

  it('unticking a session updates the total and the payload', async () => {
    accounts = [real];
    render(<DepositPrepareDialog group={group} onClose={jest.fn()} onCreated={jest.fn()} />);
    fireEvent.click(within(screen.getByTestId('prepare-sessions')).getAllByRole('checkbox')[1]);
    expect(screen.getByTestId('prepare-total').textContent).toContain('100');
    fireEvent.click(screen.getByRole('button', { name: 'prepare.submit' }));
    await waitFor(() => expect(createMutate).toHaveBeenCalled());
    expect((createMutate.mock.calls[0][0] as { session_ids: string[] }).session_ids).toEqual(['1']);
  });

  it('refuses to submit with only a MOCK account available', async () => {
    accounts = [mock];
    render(<DepositPrepareDialog group={group} onClose={jest.fn()} onCreated={jest.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'prepare.submit' }));
    await waitFor(() => expect(screen.getByText('prepare.noAccountSelected')).toBeTruthy());
    expect(createMutate).not.toHaveBeenCalled();
  });

  it('refuses an empty selection', async () => {
    accounts = [real];
    render(<DepositPrepareDialog group={group} onClose={jest.fn()} onCreated={jest.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: 'prepare.selectNone' }));
    fireEvent.click(screen.getByRole('button', { name: 'prepare.submit' }));
    await waitFor(() => expect(screen.getByText('prepare.noSession')).toBeTruthy());
    expect(createMutate).not.toHaveBeenCalled();
  });
});

describe('deposit dialogs', () => {
  const deposit = {
    id: 'd-1',
    reference: 'DEP-20261222-AYUNTAMI-ABC123',
    expected_amount: 150000,
    confirmed_amount: null,
    currency: 'XAF',
    entity_name: 'Ayuntamiento',
    prepared_at: new Date().toISOString(),
  };

  it('send refuses an empty form and a forbidden file type', async () => {
    render(<DepositSendDialog deposit={deposit} onClose={jest.fn()} />);
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(['x'], 'slip.docx', { type: 'application/msword' })] },
    });
    fireEvent.click(screen.getByRole('button', { name: 'dialogs.send.submit' }));
    await waitFor(() => expect(screen.getByText('errors.codes.DOCUMENT_TYPE_NOT_ALLOWED')).toBeTruthy());
    expect(screen.getByText(/dialogs.send.numberMin/)).toBeTruthy();
    expect(sendMutate).not.toHaveBeenCalled();
  });

  it('send submits slip number, date (today by default) and the scan', async () => {
    render(<DepositSendDialog deposit={deposit} onClose={jest.fn()} />);
    fireEvent.change(screen.getByLabelText('dialogs.send.number'), { target: { value: ' BOR-001 ' } });
    const slip = new File(['%PDF-1.4'], 'slip.pdf', { type: 'application/pdf' });
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, { target: { files: [slip] } });
    fireEvent.click(screen.getByRole('button', { name: 'dialogs.send.submit' }));
    await waitFor(() => expect(sendMutate).toHaveBeenCalled());
    const [vars] = sendMutate.mock.calls[0] as [{ id: string; input: { slip_number: string; slip_date: string; slip: File } }];
    expect(vars.id).toBe('d-1');
    expect(vars.input.slip_number).toBe('BOR-001');
    expect(vars.input.slip_date).toMatch(/^\d{4}-\d{2}-\d{2}$/);
    expect(vars.input.slip).toBe(slip);
  });

  it('send refuses a slip date in the future', async () => {
    render(<DepositSendDialog deposit={deposit} onClose={jest.fn()} />);
    fireEvent.change(screen.getByLabelText('dialogs.send.number'), { target: { value: 'BOR-001' } });
    fireEvent.change(screen.getByLabelText('dialogs.send.date'), { target: { value: '2099-01-01' } });
    fireEvent.change(document.querySelector('input[type="file"]') as HTMLInputElement, {
      target: { files: [new File(['%PDF'], 's.pdf', { type: 'application/pdf' })] },
    });
    // The native max attribute already blocks a click-submit; the zod rule is the second barrier.
    fireEvent.submit(screen.getByRole('button', { name: 'dialogs.send.submit' }).closest('form') as HTMLFormElement);
    await waitFor(() => expect(screen.getByText('errors.codes.INVALID_SLIP_DATE')).toBeTruthy());
    expect(sendMutate).not.toHaveBeenCalled();
  });

  it('manual confirmation needs a positive amount and a 10-character note', async () => {
    render(<DepositConfirmDialog deposit={deposit} onClose={jest.fn()} />);
    fireEvent.change(screen.getByLabelText('dialogs.confirm.amount'), { target: { value: '0' } });
    fireEvent.change(screen.getByLabelText('dialogs.confirm.label'), { target: { value: 'court' } });
    fireEvent.click(screen.getByRole('button', { name: 'dialogs.confirm.submit' }));
    await waitFor(() => expect(screen.getByText('errors.codes.INVALID_AMOUNT')).toBeTruthy());
    expect(screen.getByText(/dialogs.noteMin/)).toBeTruthy();
    expect(confirmMutate).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('dialogs.confirm.amount'), { target: { value: '149500' } });
    fireEvent.change(screen.getByLabelText('dialogs.confirm.label'), { target: { value: 'Avis de crédit BANGE du 22/12' } });
    fireEvent.click(screen.getByRole('button', { name: 'dialogs.confirm.submit' }));
    await waitFor(() => expect(confirmMutate).toHaveBeenCalled());
    expect(confirmMutate.mock.calls[0][0]).toEqual({ id: 'd-1', amount: 149500, note: 'Avis de crédit BANGE du 22/12' });
  });
});

describe('StatementLinePanel', () => {
  const line = (extra: Record<string, unknown> = {}) => ({
    id: 'l-1',
    statement_id: 's-1',
    account_id: 'a-1',
    bank_code: 'BANGE',
    entity_code: 'TESORO',
    value_date: '2026-12-21',
    amount: 150000,
    currency: 'XAF',
    bank_reference: 'NONREF',
    customer_reference: null,
    description: 'VERSEMENT ESPECES BOR-001',
    match_status: 'unmatched',
    match_type: null,
    deposit_id: null,
    bank_transaction_id: null,
    reversement_batch_id: null,
    matched_at: null,
    note: null,
    matched_by_name: null,
    age_days: 1,
    ...extra,
  });

  it('a matched line can only be disputed', () => {
    render(<StatementLinePanel line={line({ match_status: 'matched', match_type: 'deposit', matched_at: '2026-12-21T10:00:00Z' })} onDone={jest.fn()} />);
    expect(screen.getByRole('button', { name: /actions.dispute/ })).toBeTruthy();
    expect(screen.queryByRole('button', { name: /actions.match/ })).toBeNull();
    expect(screen.queryByRole('button', { name: /actions.ignore/ })).toBeNull();
    expect(screen.getByText(/panel.automatic/)).toBeTruthy();
  });

  it('an ignored line has no action', () => {
    render(<StatementLinePanel line={line({ match_status: 'ignored' })} onDone={jest.fn()} />);
    expect(screen.getByText('panel.noAction')).toBeTruthy();
    expect(screen.queryAllByRole('button')).toHaveLength(0);
  });

  it('match: choose a candidate (credit → deposit / gateway only) and justify', async () => {
    candidates = {
      deposit: [{ id: 'd-1', reference: 'DEP-1', entity_code: 'TESORO', expected_amount: 150000, slip_number: 'BOR-001', slip_date: '2026-12-21' }],
      gateway: [],
      reversement: [{ id: 'r-1', reference: 'REV-1', beneficiary_entity_code: 'X', total_amount: 150000, transfer_reference: null, value_date: null, status: 'executed' }],
    };
    render(<StatementLinePanel line={line()} onDone={jest.fn()} />);
    expect(screen.queryByText('REV-1')).toBeNull();
    const matchButton = screen.getByRole('button', { name: /actions.match/ }) as HTMLButtonElement;
    expect(matchButton.disabled).toBe(true);
    fireEvent.click(screen.getByRole('radio', { name: /DEP-1/ }));
    expect(screen.getByRole('radio', { name: /DEP-1/ }).getAttribute('aria-checked')).toBe('true');
    fireEvent.change(screen.getByLabelText('panel.note'), { target: { value: 'court' } });
    fireEvent.click(screen.getByRole('button', { name: /actions.match/ }));
    await waitFor(() => expect(screen.getByText(/panel.noteMin/)).toBeTruthy());
    expect(matchMutate).not.toHaveBeenCalled();
    fireEvent.change(screen.getByLabelText('panel.note'), { target: { value: 'Bordereau BOR-001 dans le libellé' } });
    fireEvent.click(screen.getByRole('button', { name: /actions.match/ }));
    await waitFor(() => expect(matchMutate).toHaveBeenCalled());
    expect(matchMutate.mock.calls[0][0]).toEqual({
      lineId: 'l-1',
      input: { match_type: 'deposit', target_id: 'd-1', note: 'Bordereau BOR-001 dans le libellé' },
    });
  });

  it('ignore posts the status with the note', async () => {
    render(<StatementLinePanel line={line({ amount: -2500 })} onDone={jest.fn()} />);
    expect(screen.getByText('panel.noCandidates')).toBeTruthy();
    fireEvent.change(screen.getByLabelText('panel.note'), { target: { value: 'Frais de tenue de compte' } });
    fireEvent.click(screen.getByRole('button', { name: /actions.ignore/ }));
    await waitFor(() => expect(statusMutate).toHaveBeenCalled());
    expect(statusMutate.mock.calls[0][0]).toEqual({ lineId: 'l-1', input: { status: 'ignored', note: 'Frais de tenue de compte' } });
  });
});

describe('statement import', () => {
  const result = {
    statements: [
      { id: 's1', account_id: 'a1', bank_code: 'BANGE', statement_ref: 'STMT-1', lines: 12, continuity_ok: true, opening_date: '2026-12-01', closing_date: '2026-12-15' },
      { id: 's2', account_id: 'a2', bank_code: 'CCEI', statement_ref: 'STMT-2', lines: 3, continuity_ok: false, opening_date: '2026-12-01', closing_date: '2026-12-15' },
    ],
    lines: 15,
    auto_matched: 4,
  };

  it('shows the counts, auto-matched lines and the continuity warning', () => {
    render(<ImportResult result={result} />);
    expect(screen.getByRole('status').textContent).toContain('"statements":2');
    expect(screen.getByRole('status').textContent).toContain('"matched":4');
    expect(screen.getByRole('alert').textContent).toContain('import.continuityBroken');
    expect(screen.getByText('import.continuity.broken')).toBeTruthy();
    expect(screen.getByText('import.continuity.ok')).toBeTruthy();
  });

  it('no continuity warning when every statement chains (or is the first one)', () => {
    render(<ImportResult result={{ ...result, statements: [{ ...result.statements[0], continuity_ok: null }] }} />);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByText('import.continuity.first')).toBeTruthy();
  });

  it('the dialog shows the result once imported, and refuses an empty file before', async () => {
    const { rerender } = render(<StatementImportDialog onClose={jest.fn()} />);
    fireEvent.click(screen.getByRole('button', { name: /import.submit/ }));
    await waitFor(() => expect(screen.getByText('errors.codes.EMPTY')).toBeTruthy());
    importState = { isPending: false, data: result };
    rerender(<StatementImportDialog onClose={jest.fn()} />);
    expect(screen.getByTestId('import-result')).toBeTruthy();
  });
});

describe('badges', () => {
  it('translated deposit and line statuses', () => {
    render(
      <>
        <DepositStatusBadge status="in_transit" />
        <LineStatusBadge status="disputed" />
      </>,
    );
    expect(screen.getByText('status.in_transit')).toBeTruthy();
    expect(screen.getByText('lineStatus.disputed')).toBeTruthy();
  });
});

describe('CashCountForm cheques', () => {
  const denominations = { notes: [10000], coins: [500] };
  const detail = (extra: Record<string, unknown>) => ({
    id: 'cs-1',
    kind: 'counter',
    status: 'remitted',
    expected_cash_total: 10000,
    expected_check: 0,
    check_count: 0,
    ...extra,
  });

  it('hides the cheque inputs when the drawer holds no cheque', () => {
    render(<CashCountForm detail={detail({})} denominations={denominations} />);
    expect(screen.queryByText(/billetage.checkCount/)).toBeNull();
  });

  it('keeps them for a historical drawer with cheques', () => {
    render(<CashCountForm detail={detail({ check_count: 2, expected_check: 30000 })} denominations={denominations} />);
    expect(screen.getByText(/billetage.checkCount/)).toBeTruthy();
  });
});
