/**
 * Phase L4 — licence payment journey (mobile): instalment plan (option 1) vs
 * pay-now (option 2), plan creation + first tranche, tranche retry, active
 * plan, structured backend errors, helpers mirroring the backend rules.
 */
import { act, renderHook, waitFor } from '@testing-library/react-native';
import { Linking } from 'react-native';

import * as bundleApi from '../services/bundle-api';
import { useBundleWizard } from '../services/bundle-hooks';
import {
  apiErrorMessage,
  canSubmitMethod,
  electronicMethods,
  findElectronicMethod,
  isValidGqPhone,
  splitEqual,
} from '../utils/payment';
import type { BundleInitiateResponse, InstallmentPlan, LicencePaymentOptions } from '../types';
import type { RequestPaymentMethodInfo } from '@modules/payments/types/payments.types';

jest.mock('../services/bundle-api');
jest.mock('@modules/wizard/services/wizard-api', () => ({}));
jest.mock('@core/i18n', () => ({ getCurrentLanguage: () => 'fr' }));

const api = bundleApi as jest.Mocked<typeof bundleApi>;

const licence = {
  license_id: 'lic-1', already_complete: false, license_status: 'open', total_amount: 350001,
  amount_paid: 50000, amount_remaining: 300001, fiscal_year: 2026, currency: 'XAF',
  processing_modes_available: ['per_line', 'consolidated'], processing_mode_locked: 'per_line',
  company: { id: 'c-1', legal_name: 'ACME' },
  obligations: [
    { id: 'o1', total: 200000, is_payable: true },
    { id: 'o2', total: 150001, is_payable: true },
  ],
} as unknown as BundleInitiateResponse;

const plan = (over: Partial<InstallmentPlan> = {}): InstallmentPlan => ({
  id: 'plan-1', license_id: 'lic-1', status: 'active', installments_count: 3, frequency: 'monthly',
  processing_mode: 'per_line', total_amount: 300001, amount_paid: 0, remaining: 300001,
  obligation_ids: ['o1', 'o2'], first_due_date: '2026-12-18', last_due_date: '2027-02-18',
  created_at: null, cancelled_at: null, defaulted_at: null, completed_at: null, next_installment_seq: 1,
  installments: [1, 2, 3].map((seq) => ({
    seq, due_date: '2027-01-18', amount: 100000, status: 'pending' as const,
    payment_id: null, payment_reference: null, paid_at: null, payable: seq === 1,
  })),
  ...over,
});

const MUNI = { code: 'MUNI_DINERO', name: 'Muni Dinero', flow: 'push_request' as const, push_timeout_seconds: 180 };
const GETESA = { code: 'GETESA_MONEY', name: 'GETESA Money', flow: 'payer_initiated' as const, push_timeout_seconds: null };
const method = (over: Partial<RequestPaymentMethodInfo>): RequestPaymentMethodInfo => ({
  code: 'mobile_money', label_es: 'Mobile Money', label_en: 'Mobile Money', label_fr: 'Mobile Money',
  processor_type: 'gateway_api', requires_phone: true, requires_redirect: false, requires_agent_validation: false,
  providers: [MUNI], requires_provider_choice: false,
  ...over,
});
const cashMethod = method({
  code: 'cash', processor_type: 'manual', requires_phone: false, requires_agent_validation: true,
  providers: [], label_es: 'Efectivo', label_en: 'Cash', label_fr: 'Espèces',
});

const options = (over: Partial<LicencePaymentOptions> = {}): LicencePaymentOptions => ({
  license_id: 'lic-1', fiscal_year: 2026, license_status: 'open', collector_entity_code: 'TESORO',
  processing_mode: null, processing_mode_locked: null,
  payable_obligations: [
    { id: 'o1', fee_type: 'tesoro', beneficiary_entity_code: 'TESORO', service_name: 'A', service_code: 'A', amount: 200000, penalty_amount: 0, amount_paid: 50000, remaining: 150000, status: 'pending', due_date: null },
    { id: 'o2', fee_type: 'municipal', beneficiary_entity_code: 'AYUNTAMIENTO', service_name: 'B', service_code: 'B', amount: 150001, penalty_amount: 0, amount_paid: 0, remaining: 150001, status: 'pending', due_date: null },
  ],
  total_remaining: 300001, obligations_in_payment: 0,
  installments: {
    eligible: true, reason: null, frequency: 'monthly', deadline: '2027-03-31', bundle_max_installments: 4,
    max_installments: 3, allowed_counts: [2, 3], previews: [], public_visible: false,
  },
  active_plan: null,
  payment_methods: [method({}), cashMethod],
  ...over,
});

const payResult = { success: true, service_request_id: 'sr', payment_id: 'pay-1', payment_reference: 'CSH-1', total_amount: 100000, obligations_count: 2, processing_mode: 'per_line' };

async function ready(opts = options()) {
  api.getMyCompanies.mockResolvedValue({ companies: [] } as never);
  api.initiate.mockResolvedValue(licence);
  api.getPaymentOptions.mockResolvedValue(opts);
  const hook = renderHook(() => useBundleWizard());
  act(() => hook.result.current.selectCompany(licence.company!));
  await act(async () => { await hook.result.current.goNext(); });
  await waitFor(() => expect(hook.result.current.paymentOptions).not.toBeNull());
  await act(async () => { await hook.result.current.goNext(); }); // → payment step
  expect(hook.result.current.currentStep).toBe(4);
  return hook;
}

describe('helpers', () => {
  it('only offers electronic methods served by a ready provider (F6b)', () => {
    const card = method({ code: 'card', requires_phone: false, providers: [] });
    expect(electronicMethods([method({}), cashMethod, card]).map((m) => m.code)).toEqual(['mobile_money', 'card']);
    expect(electronicMethods(undefined)).toEqual([]);
    expect(findElectronicMethod([cashMethod], 'mobile_money')).toBeUndefined();
    // Not offered → cannot be submitted, whatever the phone.
    expect(canSubmitMethod('mobile_money', '222123456', undefined)).toBe(false);
    const twoWallets = method({ providers: [MUNI, GETESA], requires_provider_choice: true });
    expect(canSubmitMethod('mobile_money', '', twoWallets, null)).toBe(false);
    expect(canSubmitMethod('mobile_money', '', twoWallets, 'GETESA_MONEY')).toBe(true);
    expect(canSubmitMethod('mobile_money', '', twoWallets, 'MUNI_DINERO')).toBe(false);
    expect(canSubmitMethod('mobile_money', '555123456', twoWallets, 'MUNI_DINERO')).toBe(true);
  });

  it('validates GQ numbers like the backend', () => {
    expect(isValidGqPhone('222123456')).toBe(true);
    expect(isValidGqPhone('+240 222 123 456')).toBe(true);
    expect(isValidGqPhone('2221234')).toBe(false);
    // F6b: one shared rule — operator prefixes 222/333/551/555 only.
    expect(isValidGqPhone('00240 555 123 456')).toBe(true);
    expect(isValidGqPhone('123456789')).toBe(false);
    expect(canSubmitMethod('mobile_money', '12', method({}))).toBe(false);
    expect(canSubmitMethod('mobile_money', '222123456', method({}))).toBe(true);
    expect(canSubmitMethod('cash', '')).toBe(true);
    expect(canSubmitMethod(null, '')).toBe(false);
  });

  it('splits like the backend', () => {
    expect(splitEqual(5000001, 4)).toEqual([1250000, 1250000, 1250000, 1250001]);
  });

  it('reads the localized message of a structured backend error, never an object', () => {
    const err = { response: { data: { detail: { code: 'PLAN_ALREADY_ACTIVE', message_es: 'es', message_fr: 'fr', message_en: 'en' } } } };
    expect(apiErrorMessage(err, 'fr', 'x')).toBe('fr');
    expect(apiErrorMessage({ response: { data: { detail: 'plain' } } }, 'en', 'x')).toBe('plain');
    expect(apiErrorMessage(new Error('boom'), 'es', 'fallback')).toBe('fallback');
  });
});

describe('useBundleWizard (mobile) — payment step', () => {
  beforeEach(() => { jest.spyOn(Linking, 'openURL').mockResolvedValue(true); });

  it('keeps the locked mode and uses the remaining due', async () => {
    const { result } = await ready();
    expect(result.current.selectedMode).toBe('per_line');
    expect(result.current.selectedRemaining).toBe(300001);
  });

  it('option 1: creates the plan then pays tranche 1; a retry never re-creates it', async () => {
    const { result } = await ready();
    api.createPaymentPlan.mockResolvedValue(plan());
    api.payInstallment
      .mockRejectedValueOnce({ response: { data: { detail: { code: 'X', message_fr: 'Opérateur indisponible' } } } })
      .mockResolvedValueOnce({ ...payResult, installment_seq: 1 });
    act(() => { result.current.setPaymentSchedule('installments'); });
    expect(result.current.installmentsCount).toBe(2);
    act(() => { result.current.setPaymentMethod('cash'); result.current.setInstallmentsCount(3); });
    expect(result.current.canGoNext).toBe(true);

    await act(async () => { await result.current.submitPayment(); });
    expect(api.createPaymentPlan).toHaveBeenCalledWith('lic-1', {
      installments_count: 3, processing_mode: 'per_line', obligation_ids: ['o1', 'o2'],
    });
    expect(result.current.error).toBe('Opérateur indisponible');

    await act(async () => { await result.current.submitPayment(); });
    expect(api.createPaymentPlan).toHaveBeenCalledTimes(1);
    expect(api.payInstallment).toHaveBeenLastCalledWith('lic-1', 'plan-1', 1, { payment_method: 'cash' });
    expect(result.current.paymentResult?.installment_seq).toBe(1);
    expect(api.initiatePayment).not.toHaveBeenCalled();
  });

  it('option 2: pay now sends one bundle payment with a validated phone', async () => {
    const { result } = await ready();
    api.initiatePayment.mockResolvedValue({ ...payResult, redirect_url: 'https://pay.example/x' });
    act(() => { result.current.setPaymentMethod('mobile_money'); result.current.setPhoneNumber('12345'); });
    expect(result.current.canGoNext).toBe(false);
    act(() => { result.current.setPhoneNumber('222123456'); });
    expect(result.current.canGoNext).toBe(true);
    await act(async () => { await result.current.submitPayment(); });
    expect(api.initiatePayment).toHaveBeenCalledWith(expect.objectContaining({
      license_id: 'lic-1', payment_method: 'mobile_money', phone_number: '+240222123456',
    }));
    expect(Linking.openURL).toHaveBeenCalledWith('https://pay.example/x');
  });

  it('F6b: a phone approval opens no browser and lands on the waiting confirmation; retry goes back', async () => {
    const { result } = await ready();
    api.initiatePayment.mockResolvedValue({
      ...payResult,
      action_type: 'wait_confirmation',
      expires_at: '2026-12-21T10:03:00Z',
      instructions: {
        flow: 'push_request', payment_reference: 'MM-1', payer_phone_masked: '+240*****3456',
        merchant_code: null, ussd_code: null,
      },
    });
    act(() => { result.current.setPaymentMethod('mobile_money'); result.current.setPhoneNumber('+240 555 123 456'); });
    await act(async () => { await result.current.submitPayment(); });
    expect(api.initiatePayment).toHaveBeenCalledWith(expect.objectContaining({ phone_number: '+240555123456' }));
    expect(Linking.openURL).not.toHaveBeenCalled();
    expect(result.current.currentStep).toBe(5);
    expect(result.current.paymentResult?.instructions?.flow).toBe('push_request');

    api.getPaymentOptions.mockClear();
    await act(async () => { await result.current.retryPayment(); });
    expect(result.current.currentStep).toBe(4);
    expect(result.current.paymentResult).toBeNull();
    expect(api.getPaymentOptions).toHaveBeenCalledWith('lic-1');
  });

  it('F6b: several wallets — the payer picks one, provider_code is sent, phone only for a push wallet', async () => {
    const { result } = await ready(options({
      payment_methods: [method({ providers: [MUNI, GETESA], requires_provider_choice: true }), cashMethod],
    }));
    api.initiatePayment.mockResolvedValue({
      ...payResult,
      action_type: 'payer_instructions',
      instructions: { flow: 'payer_initiated', payment_reference: 'MM-2', payer_phone_masked: null, merchant_code: '12345', ussd_code: '*222#' },
    });
    act(() => { result.current.setPaymentMethod('mobile_money'); });
    expect(result.current.canGoNext).toBe(false); // wallet not chosen yet
    act(() => { result.current.setProviderCode('GETESA_MONEY'); });
    expect(result.current.canGoNext).toBe(true); // merchant-code wallet: no phone
    await act(async () => { await result.current.submitPayment(); });
    const body = api.initiatePayment.mock.calls[0][0];
    expect(body).toMatchObject({ payment_method: 'mobile_money', provider_code: 'GETESA_MONEY' });
    expect(body).not.toHaveProperty('phone_number');
    expect(Linking.openURL).not.toHaveBeenCalled();
    expect(result.current.currentStep).toBe(5);

    // Changing method resets the wallet; a push wallet needs the phone.
    act(() => { result.current.setPaymentMethod('cash'); result.current.setPaymentMethod('mobile_money'); });
    expect(result.current.providerCode).toBeNull();
  });

  it('F6b: an instalment of an active plan sends the chosen wallet too', async () => {
    const { result } = await ready(options({
      active_plan: plan({ next_installment_seq: 2 }),
      payment_methods: [method({ providers: [MUNI, GETESA], requires_provider_choice: true }), cashMethod],
    }));
    api.payInstallment.mockResolvedValue({ ...payResult, installment_seq: 2 });
    act(() => {
      result.current.setPaymentMethod('mobile_money');
      result.current.setProviderCode('MUNI_DINERO');
      result.current.setPhoneNumber('333 123 456');
    });
    expect(result.current.canGoNext).toBe(true);
    await act(async () => { await result.current.submitPayment(); });
    expect(api.payInstallment).toHaveBeenCalledWith('lic-1', 'plan-1', 2, {
      payment_method: 'mobile_money', phone_number: '+240333123456', provider_code: 'MUNI_DINERO',
    });
  });

  it('F6b: a routing refusal shows the localized backend message', async () => {
    const { result } = await ready();
    api.initiatePayment.mockRejectedValue({
      response: { data: { detail: { code: 'PROVIDER_REQUIRED', message_fr: 'Choisissez le portefeuille mobile avec lequel payer' } } },
    });
    act(() => { result.current.setPaymentMethod('mobile_money'); result.current.setPhoneNumber('222123456'); });
    await act(async () => { await result.current.submitPayment(); });
    expect(result.current.error).toBe('Choisissez le portefeuille mobile avec lequel payer');
    expect(result.current.currentStep).toBe(4);
  });

  it('an active plan makes the step pay its next tranche', async () => {
    const { result } = await ready(options({ active_plan: plan({ next_installment_seq: 2 }) }));
    api.payInstallment.mockResolvedValue({ ...payResult, installment_seq: 2 });
    act(() => { result.current.setPaymentMethod('cash'); });
    await act(async () => { await result.current.submitPayment(); });
    expect(api.payInstallment).toHaveBeenCalledWith('lic-1', 'plan-1', 2, { payment_method: 'cash' });
  });

  it('paying now stays possible when the options cannot be loaded', async () => {
    api.getMyCompanies.mockResolvedValue({ companies: [] } as never);
    api.initiate.mockResolvedValue(licence);
    api.getPaymentOptions.mockRejectedValue(new Error('down'));
    const { result } = renderHook(() => useBundleWizard());
    act(() => result.current.selectCompany(licence.company!));
    await act(async () => { await result.current.goNext(); });
    await waitFor(() => expect(result.current.paymentOptionsUnavailable).toBe(true));
    expect(result.current.selectedRemaining).toBe(350001);
  });
});
