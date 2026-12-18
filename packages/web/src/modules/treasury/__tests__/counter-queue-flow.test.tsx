/**
 * Counter screen flow (phase D): scan → lookup → single result is claimed
 * and opened; a payment held by another agent is never claimed.
 */
import { it, expect, jest, beforeEach, beforeAll } from '@jest/globals';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { QueueItem } from '../types/queue';

jest.mock('next-intl', () => ({
  useTranslations: () => (key: string, values?: Record<string, unknown>) =>
    values ? `${key}:${JSON.stringify(values)}` : key,
  useLocale: () => 'fr',
}));
jest.mock('next/navigation', () => ({ useRouter: () => ({ push: jest.fn(), replace: jest.fn() }) }));
jest.mock('@/hooks/use-toast', () => ({ useToast: () => ({ toast: jest.fn() }) }));
jest.mock('@/core/api/client', () => ({ __esModule: true, default: { get: jest.fn(), post: jest.fn() } }));
jest.mock('../hooks/useTreasuryLocations', () => ({ useTreasuryLocations: () => ({ data: [] }) }));
jest.mock('../components/PaymentDetailPanel', () => ({
  PaymentDetailPanel: ({ payment }: { payment: { paymentReference: string } }) => (
    <div data-testid="detail">{payment.paymentReference}</div>
  ),
}));

const item = (over: Partial<QueueItem> = {}): QueueItem => ({
  paymentId: 'p-1',
  paymentReference: 'PAY-2026-000123',
  amount: 15000,
  currency: 'XAF',
  paymentMethod: 'cash',
  workflowStatus: 'pending_agent_review',
  createdAt: new Date().toISOString(),
  slaTargetDate: null,
  payerName: 'Citizen',
  serviceReference: 'SRV-1',
  workflowCode: null,
  batchReference: null,
  treasuryLocationId: null,
  treasuryLocationName: null,
  claimedByMe: false,
  claimedByOther: false,
  claimExpiresAt: null,
  ...over,
});

const api = {
  getQueue: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  lookupQueue: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  claimPayment: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  claimNext: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  renewClaim: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  releaseClaim: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  getPaymentDetails: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  validatePayment: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  rejectPayment: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
  escalatePayment: jest.fn<(...args: unknown[]) => Promise<unknown>>(),
};
jest.mock('../services/api', () => ({ treasuryApi: api, default: api }));

function renderScreen() {
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const { CounterQueue } = require('../components/CounterQueue');
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <CounterQueue />
    </QueryClientProvider>,
  );
}

// First require compiles the whole component tree (slow on CI runners).
jest.setTimeout(120_000);

beforeAll(() => {
  window.matchMedia = jest.fn().mockReturnValue({ matches: true }) as unknown as typeof window.matchMedia;
});

beforeEach(() => {
  jest.clearAllMocks();
  api.getQueue.mockResolvedValue({ items: [], nextCursor: null, counts: { site: 0, entity: 0, mine: 0 } });
  api.releaseClaim.mockResolvedValue({ paymentId: 'p-1', released: true });
  api.getPaymentDetails.mockResolvedValue({ id: 'p-1', paymentReference: 'PAY-2026-000123' });
});

it('claims and opens the single payment found by a scanned slip QR', async () => {
  api.lookupQueue.mockResolvedValue([item()]);
  api.claimPayment.mockResolvedValue({
    paymentId: 'p-1',
    claimExpiresAt: new Date(Date.now() + 15 * 60 * 1000).toISOString(),
  });
  renderScreen();

  const input = screen.getByLabelText('scanLabel');
  fireEvent.change(input, { target: { value: 'FACILPAY|PAY-2026-000123|abcdef0123456789abcdef01\n' } });
  fireEvent.keyDown(input, { key: 'Enter' });

  await waitFor(() => expect(api.lookupQueue).toHaveBeenCalledWith('FACILPAY|PAY-2026-000123|abcdef0123456789abcdef01'));
  await waitFor(() => expect(api.claimPayment).toHaveBeenCalledWith('p-1'));
  expect((await screen.findByTestId('detail')).textContent).toBe('PAY-2026-000123');
});

it('lists several results (batch) without claiming, and never claims a payment held by another agent', async () => {
  api.lookupQueue.mockResolvedValue([
    item({ paymentId: 'p-1', claimedByOther: true }),
    item({ paymentId: 'p-2', paymentReference: 'PAY-2026-000124' }),
  ]);
  renderScreen();

  const input = screen.getByLabelText('scanLabel');
  fireEvent.change(input, { target: { value: 'LOT-2026-0001' } });
  fireEvent.keyDown(input, { key: 'Enter' });

  expect(await screen.findByText(/lookupResults/)).toBeTruthy();
  expect(api.claimPayment).not.toHaveBeenCalled();

  const taken = screen.getByRole('button', { name: /PAY-2026-000123/ });
  expect((taken as HTMLButtonElement).disabled).toBe(true);
  fireEvent.click(taken);
  expect(api.claimPayment).not.toHaveBeenCalled();
});
