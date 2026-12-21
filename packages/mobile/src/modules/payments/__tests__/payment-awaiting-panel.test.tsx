/**
 * F6b — waiting panel: phone approval countdown, merchant-code instructions
 * (copy), and the expired / completed verdicts read from the status poll.
 */
import { act, fireEvent, render, screen } from '@testing-library/react-native';
import * as Clipboard from 'expo-clipboard';

import { ThemeProvider } from '@core/theme';
import { PaymentAwaitingPanel } from '../components/payment-awaiting-panel';
import { usePaymentStatusPolling } from '../services/payments-hooks';
import type { PaymentInstructions } from '../types/payments.types';

jest.mock('../services/payments-hooks', () => ({
  PAYMENTS_QUERY_KEYS: { serviceRequestStatus: (id: string) => ['payments', 'service-request-status', id] },
  usePaymentStatusPolling: jest.fn(),
}));
const mockRemoveQueries = jest.fn();
jest.mock('@tanstack/react-query', () => ({ useQueryClient: () => ({ removeQueries: mockRemoveQueries }) }));
jest.mock('expo-clipboard', () => ({ setStringAsync: jest.fn().mockResolvedValue(true) }));
jest.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => (opts ? `${key}:${Object.values(opts).join(',')}` : key),
  }),
}));

const polling = usePaymentStatusPolling as jest.Mock;
const NOW = Date.parse('2026-12-21T10:00:00Z');

function poll(data: Record<string, unknown> | undefined) {
  polling.mockReturnValue({ data, dataUpdatedAt: data ? NOW + 1 : 0, isLoading: !data });
}

function renderPanel(props: Partial<React.ComponentProps<typeof PaymentAwaitingPanel>> = {}) {
  const onRetry = jest.fn();
  render(
    <ThemeProvider forcedColorScheme="light">
      <PaymentAwaitingPanel serviceRequestId="sr-1" flow="push_request" onRetry={onRetry} {...props} />
    </ThemeProvider>,
  );
  return { onRetry };
}

beforeEach(() => {
  jest.useFakeTimers();
  jest.setSystemTime(NOW);
});
afterEach(() => {
  jest.useRealTimers();
});

it('push: asks to confirm on the masked phone with a live countdown', () => {
  poll({ status: 'processing', last_payment_status: 'pending' });
  renderPanel({ expiresAt: '2026-12-21T10:03:00Z', phoneMasked: '+240*****3456' });

  expect(screen.getByText('payments.awaiting.confirmOnPhoneMasked:+240*****3456')).toBeTruthy();
  expect(screen.getByText('3:00')).toBeTruthy();
  act(() => { jest.advanceTimersByTime(5000); });
  expect(screen.getByText('2:55')).toBeTruthy();
  // The cached status of a previous attempt is dropped before polling.
  expect(mockRemoveQueries).toHaveBeenCalledWith({
    queryKey: ['payments', 'service-request-status', 'sr-1'], exact: true,
  });
});

const SERVER_INSTRUCTIONS: PaymentInstructions = {
  flow: 'payer_initiated', payment_reference: 'REF-9', payer_phone_masked: null,
  merchant_code: '12345', ussd_code: '*222#',
};

it('payer_initiated: shows the SERVER instructions (status poll), each copyable', async () => {
  poll({ status: 'processing', last_payment_status: 'pending', instructions: SERVER_INSTRUCTIONS });
  renderPanel({ flow: 'payer_initiated' });

  expect(screen.getByText('payments.awaiting.payFromWallet')).toBeTruthy();
  expect(screen.getByText('12345')).toBeTruthy();
  expect(screen.getByText('REF-9')).toBeTruthy();
  expect(screen.getByText('*222#')).toBeTruthy();
  await act(async () => {
    fireEvent.press(screen.getByLabelText('payments.awaiting.copyA11y:payments.awaiting.merchantCode'));
  });
  expect(Clipboard.setStringAsync).toHaveBeenCalledWith('12345');
});

it('expired (last_payment_status cancelled): offers to try again', () => {
  poll({ status: 'pending', last_payment_status: 'cancelled' });
  const { onRetry } = renderPanel({ expiresAt: '2026-12-21T09:59:00Z' });

  expect(screen.getByText('payments.awaiting.expired')).toBeTruthy();
  fireEvent.press(screen.getByLabelText('payments.awaiting.retryA11y'));
  expect(onRetry).toHaveBeenCalledTimes(1);
});

it('completed: success and notifies the phase once', () => {
  poll({ status: 'completed', paid: true, last_payment_status: 'completed' });
  const onPhaseChange = jest.fn();
  renderPanel({ onPhaseChange });

  expect(screen.getByText('payments.awaiting.completed')).toBeTruthy();
  expect(onPhaseChange).toHaveBeenCalledWith('completed');
  expect(onPhaseChange).toHaveBeenCalledTimes(1);
});

it('payer_initiated in the initiating screen: in-memory response until the poll answers', () => {
  poll({ status: 'processing', last_payment_status: 'pending' });
  renderPanel({
    flow: 'payer_initiated',
    initialInstructions: { ...SERVER_INSTRUCTIONS, merchant_code: '777', payment_reference: 'MEM-1' },
  });
  expect(screen.getByText('777')).toBeTruthy();
  expect(screen.getByText('MEM-1')).toBeTruthy();
});

it('server instructions win over the in-memory ones', () => {
  poll({ status: 'processing', last_payment_status: 'pending', instructions: SERVER_INSTRUCTIONS });
  renderPanel({
    flow: 'payer_initiated',
    initialInstructions: { ...SERVER_INSTRUCTIONS, merchant_code: '777' },
  });
  expect(screen.getByText('12345')).toBeTruthy();
  expect(screen.queryByText('777')).toBeNull();
});

it('no instructions anywhere: generic waiting state, nothing guessed', () => {
  poll({ status: 'processing', last_payment_status: 'pending', instructions: null });
  renderPanel({ flow: 'payer_initiated' });
  expect(screen.getByText('payments.awaiting.payFromWallet')).toBeTruthy();
  expect(screen.getByText('payments.awaiting.checking')).toBeTruthy();
  expect(screen.queryByText('payments.awaiting.merchantCode')).toBeNull();
  expect(screen.queryByText('payments.awaiting.payerHint')).toBeNull();
});
