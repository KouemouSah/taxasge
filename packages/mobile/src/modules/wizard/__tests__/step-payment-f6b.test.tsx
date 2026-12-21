/**
 * F6b — wizard payment step: wallet chooser when several wallets serve
 * mobile money, phone only for a push-approval wallet, provider_code sent,
 * no browser opened for a phone approval.
 */
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react-native';
import * as WebBrowser from 'expo-web-browser';

import { ThemeProvider } from '@core/theme';
import { StepPayment } from '../components/step-payment';
import type { InitiatePaymentResult, PreparePaymentResult } from '../types/wizard.types';

jest.mock('expo-web-browser', () => ({ openBrowserAsync: jest.fn().mockResolvedValue({}) }));
// Stable `t` (like react-i18next): StepPayment re-prepares when `t` changes.
const mockT = (key: string, opts?: Record<string, unknown>) =>
  (opts ? `${key}:${Object.values(opts).join(',')}` : key);
jest.mock('react-i18next', () => ({ useTranslation: () => ({ t: mockT }) }));

const prepared: PreparePaymentResult = {
  session_id: 'ws-1',
  ready_for_payment: true,
  tariff: { base_amount: 10000, supplements: [], total_amount: 10000, currency: 'XAF' },
  total_amount: 10000,
  currency: 'XAF',
  validation_passed: true,
  errors: [],
  warnings: [],
  all_documents_uploaded: true,
  missing_documents: [],
  default_payment_method: 'mobile_money',
  payment_methods: [
    {
      code: 'mobile_money', label_es: 'Mobile Money', label_en: 'Mobile Money', label_fr: 'Mobile Money',
      processor_type: 'gateway_api', requires_phone: true, requires_redirect: false, requires_agent_validation: false,
      requires_provider_choice: true,
      providers: [
        { code: 'MUNI_DINERO', name: 'Muni Dinero', flow: 'push_request', push_timeout_seconds: 180 },
        { code: 'GETESA_MONEY', name: 'GETESA Money', flow: 'payer_initiated', push_timeout_seconds: null },
      ],
    },
    {
      code: 'cash', label_es: 'Efectivo', label_en: 'Cash', label_fr: 'Espèces',
      processor_type: 'manual', requires_phone: false, requires_redirect: false, requires_agent_validation: true,
      providers: [], requires_provider_choice: false,
    },
  ],
};

const awaitResult: InitiatePaymentResult = {
  success: true, service_request_id: 'sr-1', payment_id: 'p-1', requires_action: true,
  action_type: 'wait_confirmation', requires_appointment: false, appointment_confirmed: false,
  expires_at: '2026-12-21T10:03:00Z',
  instructions: { flow: 'push_request', payment_reference: 'MM-1', payer_phone_masked: '+240*****3456', merchant_code: null, ussd_code: null },
};

function setup(initiate = jest.fn().mockResolvedValue(awaitResult)) {
  const onPaymentComplete = jest.fn();
  render(
    <ThemeProvider forcedColorScheme="light">
      <StepPayment
        sessionId="ws-1"
        preparePayment={() => Promise.resolve(prepared)}
        initiatePayment={initiate}
        isSaving={false}
        onPaymentComplete={onPaymentComplete}
      />
    </ThemeProvider>,
  );
  return { initiate, onPaymentComplete };
}


it('requires a wallet, asks the phone for a push wallet and sends provider_code', async () => {
  const { initiate, onPaymentComplete } = setup();
  await waitFor(() => expect(screen.getByText('payments.provider.title')).toBeTruthy());
  expect(screen.queryByLabelText('payments.phone.label')).toBeNull();

  fireEvent.press(screen.getByLabelText('payments.provider.a11yOption:Muni Dinero,payments.provider.flowPush'));
  const phone = await screen.findByLabelText('payments.phone.label');
  fireEvent.changeText(phone, '+240 222 123 456');

  const pay = screen.getByRole('button', { name: new RegExp('wizard.payment.payButton') });
  await act(async () => { fireEvent.press(pay); });

  expect(initiate).toHaveBeenCalledWith({
    payment_method: 'mobile_money',
    phone_number: '+240222123456',
    provider_code: 'MUNI_DINERO',
    return_url: 'facil://wizard/payment-result?session_id=ws-1',
  });
  expect(WebBrowser.openBrowserAsync).not.toHaveBeenCalled();
  expect(onPaymentComplete).toHaveBeenCalledWith(awaitResult);
});

it('a merchant-code wallet needs no phone', async () => {
  const { initiate } = setup();
  await waitFor(() => expect(screen.getByText('payments.provider.title')).toBeTruthy());
  fireEvent.press(screen.getByLabelText('payments.provider.a11yOption:GETESA Money,payments.provider.flowPayer'));
  expect(screen.queryByLabelText('payments.phone.label')).toBeNull();

  const pay = screen.getByRole('button', { name: new RegExp('wizard.payment.payButton') });
  await act(async () => { fireEvent.press(pay); });
  expect(initiate).toHaveBeenCalledWith(expect.objectContaining({ provider_code: 'GETESA_MONEY' }));
  expect(initiate.mock.calls[0][0]).not.toHaveProperty('phone_number');
});

it('explains a routing refusal by its code', async () => {
  const initiate = jest.fn().mockRejectedValue({
    response: { data: { detail: { code: 'PAYMENT_FAILED', details: { payment_error: 'PROVIDER_NOT_AVAILABLE' } } } },
  });
  setup(initiate);
  await waitFor(() => expect(screen.getByText('payments.provider.title')).toBeTruthy());
  fireEvent.press(screen.getByLabelText('payments.provider.a11yOption:GETESA Money,payments.provider.flowPayer'));
  const pay = screen.getByRole('button', { name: new RegExp('wizard.payment.payButton') });
  await act(async () => { fireEvent.press(pay); });
  expect(await screen.findByText('payments.routingError.PROVIDER_NOT_AVAILABLE')).toBeTruthy();
});

