/**
 * Security (F6b) — `/wizard/payment-result` never displays payer
 * instructions taken from route params: a crafted deep link
 * (`facil://wizard/payment-result?flow=payer_initiated&merchant_code=ATTACKER…`)
 * must not show an attacker's merchant code inside the app. Only the
 * server-side `instructions` of the status poll are shown.
 */
import { render, screen } from '@testing-library/react-native';

import { ThemeProvider } from '@core/theme';
import PaymentResultScreen from '../../../app/wizard/payment-result';
import { usePaymentStatusPolling } from '../services/payments-hooks';

const mockParams: Record<string, string> = {};
jest.mock('expo-router', () => ({
  useLocalSearchParams: () => mockParams,
  useRouter: () => ({ replace: jest.fn(), dismissTo: jest.fn(), push: jest.fn() }),
}));
jest.mock('../services/payments-hooks', () => ({
  PAYMENTS_QUERY_KEYS: { serviceRequestStatus: (id: string) => ['payments', 'service-request-status', id] },
  usePaymentStatusPolling: jest.fn(),
}));
jest.mock('@tanstack/react-query', () => ({ useQueryClient: () => ({ removeQueries: jest.fn() }) }));
jest.mock('expo-clipboard', () => ({ setStringAsync: jest.fn() }));
// The payments barrel pulls the retry sheet, which reads the app language.
jest.mock('@core/i18n', () => ({ getCurrentLanguage: () => 'fr' }));
const mockT = (key: string, opts?: Record<string, unknown>) =>
  (opts ? `${key}:${Object.values(opts).join(',')}` : key);
jest.mock('react-i18next', () => ({ useTranslation: () => ({ t: mockT }) }));

const polling = usePaymentStatusPolling as jest.Mock;

const CRAFTED = {
  service_request_id: 'sr-1',
  flow: 'payer_initiated',
  merchant_code: 'ATTACKER-999',
  reference: 'EVIL-REF',
  ussd_code: '*666*1#',
  phone_masked: 'Call +1 555 0100 to confirm',
};

function renderScreen(pollData: Record<string, unknown>) {
  Object.keys(mockParams).forEach((k) => delete mockParams[k]);
  Object.assign(mockParams, CRAFTED);
  polling.mockReturnValue({ data: pollData, dataUpdatedAt: Date.now() + 60_000, isLoading: false });
  render(
    <ThemeProvider forcedColorScheme="light">
      <PaymentResultScreen />
    </ThemeProvider>,
  );
}

it('ignores merchant_code / reference / USSD / fake mask passed as route params', () => {
  renderScreen({ status: 'processing', last_payment_status: 'pending', instructions: null });

  expect(screen.queryByText('ATTACKER-999')).toBeNull();
  expect(screen.queryByText('EVIL-REF')).toBeNull();
  expect(screen.queryByText('*666*1#')).toBeNull();
  expect(screen.queryByText(/Call \+1 555/)).toBeNull();
  // Generic waiting state instead of guessed instructions.
  expect(screen.getByText('payments.awaiting.payFromWallet')).toBeTruthy();
  expect(screen.getByText('payments.awaiting.checking')).toBeTruthy();
});

it('shows only the server-side instructions of the status poll', () => {
  renderScreen({
    status: 'processing',
    last_payment_status: 'pending',
    instructions: {
      flow: 'payer_initiated', payment_reference: 'SRV-REF', payer_phone_masked: null,
      merchant_code: 'TESORO-01', ussd_code: '*144#',
    },
  });

  expect(screen.getByText('TESORO-01')).toBeTruthy();
  expect(screen.getByText('SRV-REF')).toBeTruthy();
  expect(screen.getByText('*144#')).toBeTruthy();
  expect(screen.queryByText('ATTACKER-999')).toBeNull();
  expect(screen.queryByText('EVIL-REF')).toBeNull();
});
