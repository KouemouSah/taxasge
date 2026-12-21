/**
 * Phase L4 — citizen licence payment journey (web):
 * instalment choice (option 1) vs pay-now (option 2), plan creation + first
 * tranche, tranche payment from the company page, single-reference
 * confirmation with collector/beneficiaries and mockSlip.
 */
import { it, expect, jest, beforeEach, describe } from '@jest/globals';
import { act, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { NextIntlClientProvider } from 'next-intl';
import type { AbstractIntlMessages } from 'next-intl';
import fr from '../../../../messages/fr.json';
import type { CitizenPaymentMethod } from '@/modules/payments/types/routing';
import type { UseBundleWizardReturn } from '../hooks/useBundleWizard';
import type {
  BundleInitiateResponse, BundlePaymentResult, InstallmentPlan, LicencePaymentOptions,
} from '../types';

jest.mock('next/link', () => ({
  __esModule: true,
  default: ({ href, children }: { href: string; children: React.ReactNode }) => <a href={href}>{children}</a>,
}));
jest.mock('@/core/api/client', () => ({ __esModule: true, default: { get: jest.fn(), post: jest.fn(), delete: jest.fn() } }));
jest.mock('@/modules/service-requests/hooks', () => ({
  useWizardSession: () => ({
    session: { sessionId: 's-1' }, timeRemaining: 900, isExpiring: false, isExpired: false,
    isLoading: false, error: null, createSession: jest.fn(), loadSession: jest.fn(),
    previewDocument: jest.fn(), deleteDocument: jest.fn(), isDocumentUploading: () => false,
  }),
}));
const mockSlip = jest.fn<(...args: unknown[]) => Promise<void>>();
jest.mock('@/modules/payments/services/api', () => ({ paymentsApi: { downloadPaymentSlip: (...a: unknown[]) => mockSlip(...a) } }));

type Fn = jest.Mock<(...args: unknown[]) => Promise<unknown>>;
const mockApi: Record<string, Fn> = {
  getMyCompanies: jest.fn(),
  initiate: jest.fn(),
  getPaymentOptions: jest.fn(),
  createPaymentPlan: jest.fn(),
  payInstallment: jest.fn(),
  initiatePayment: jest.fn(),
  cancelPaymentPlan: jest.fn(),
};
jest.mock('../services/bundle-workflow-api', () => ({
  bundleWorkflowApi: mockApi,
}));

// The suite's SWC transform does not hoist jest.mock above ES imports, so the
// modules under test are required after the mocks are registered.
/* eslint-disable @typescript-eslint/no-var-requires */
const { splitEqual, InstallmentPlanPicker } = require('../components/InstallmentPlanPicker');
const { isValidGqPhone, canSubmitMethod, offeredLicenceMethods, paymentExtras } = require('../components/PaymentMethodSelector');
const { InstallmentPlanCard } = require('../components/InstallmentPlanCard');
const { LicencePlanPanel } = require('../components/LicencePlanPanel');
const { BundleConfirmationStep } = require('../components/BundleConfirmationStep');
const { useBundleWizard } = require('../hooks/useBundleWizard');
const { BUNDLE_ERROR_CATALOG } = require('../constants/error-catalog');
/* eslint-enable @typescript-eslint/no-var-requires */

const plan = (over: Partial<InstallmentPlan> = {}): InstallmentPlan => ({
  id: 'plan-1', licenseId: 'lic-1', status: 'active', installmentsCount: 3, frequency: 'monthly',
  processingMode: 'per_line', totalAmount: 300000, amountPaid: 0, remaining: 300000,
  obligationIds: ['o1', 'o2'], firstDueDate: '2026-12-18', lastDueDate: '2027-02-18',
  createdAt: null, cancelledAt: null, defaultedAt: null, completedAt: null, nextInstallmentSeq: 1,
  installments: [
    { seq: 1, dueDate: '2026-12-18', amount: 100000, status: 'pending', paymentId: null, paymentReference: null, paidAt: null, payable: true },
    { seq: 2, dueDate: '2027-01-18', amount: 100000, status: 'pending', paymentId: null, paymentReference: null, paidAt: null, payable: false },
    { seq: 3, dueDate: '2027-02-18', amount: 100000, status: 'pending', paymentId: null, paymentReference: null, paidAt: null, payable: false },
  ],
  ...over,
});

const method = (code: string, over: Partial<CitizenPaymentMethod> = {}): CitizenPaymentMethod => ({
  code, labelEs: code, labelFr: code, labelEn: code, processorType: code === 'cash' ? 'manual' : 'gateway_api',
  requiresPhone: false, requiresRedirect: false, requiresAgentValidation: code === 'cash',
  providers: [], requiresProviderChoice: false, ...over,
});
/** Two wallets: Muni Dinero (phone approval) and GETESA Money (merchant code). */
const walletMethods = (): CitizenPaymentMethod[] => [
  method('mobile_money', {
    requiresPhone: true, requiresProviderChoice: true,
    providers: [
      { code: 'MUNI_DINERO', name: 'Muni Dinero', flow: 'push_request', pushTimeoutSeconds: 120 },
      { code: 'GETESA_MONEY', name: 'GETESA Money', flow: 'payer_initiated', pushTimeoutSeconds: null },
    ],
  }),
  method('cash'),
];

const options = (over: Partial<LicencePaymentOptions> = {}): LicencePaymentOptions => ({
  licenseId: 'lic-1', fiscalYear: 2026, licenseStatus: 'open', collectorEntityCode: 'TESORO',
  processingMode: null, processingModeLocked: null,
  payableObligations: [
    { id: 'o1', feeType: 'tesoro', beneficiaryEntityCode: 'TESORO', serviceName: 'A', serviceCode: 'A', amount: 200000, penaltyAmount: 0, amountPaid: 50000, remaining: 150000, status: 'pending', dueDate: null },
    { id: 'o2', feeType: 'municipal', beneficiaryEntityCode: 'AYUNTAMIENTO', serviceName: 'B', serviceCode: 'B', amount: 150001, penaltyAmount: 0, amountPaid: 0, remaining: 150001, status: 'pending', dueDate: null },
  ],
  totalRemaining: 300001, obligationsInPayment: 0,
  installments: {
    eligible: true, reason: null, frequency: 'monthly', deadline: '2027-03-31', bundleMaxInstallments: 4,
    maxInstallments: 3, allowedCounts: [2, 3], publicVisible: false,
    previews: [
      { installmentsCount: 2, installments: [{ seq: 1, dueDate: '2026-12-18', amount: 150000 }, { seq: 2, dueDate: '2027-01-18', amount: 150001 }] },
      { installmentsCount: 3, installments: [{ seq: 1, dueDate: '2026-12-18', amount: 100000 }, { seq: 2, dueDate: '2027-01-18', amount: 100000 }, { seq: 3, dueDate: '2027-02-18', amount: 100001 }] },
    ],
  },
  activePlan: null,
  paymentMethods: [method('mobile_money', { requiresPhone: true, providers: [{ code: 'MUNI_DINERO', name: 'Muni Dinero', flow: 'push_request', pushTimeoutSeconds: 120 }] }), method('cash')],
  ...over,
});

const payResult = (over: Partial<BundlePaymentResult> = {}): BundlePaymentResult => ({
  success: true, serviceRequestId: 'sr-1', paymentId: 'pay-1', paymentReference: 'CSH-2026-000042',
  redirectUrl: null, requiresAction: true, actionType: 'agent_validation', totalAmount: 100000,
  obligationsCount: 2, processingMode: 'per_line', collectorEntityCode: 'TESORO',
  beneficiaries: [{ entityCode: 'TESORO', subtotal: 50000, count: 1 }, { entityCode: 'AYUNTAMIENTO', subtotal: 50000, count: 1 }],
  slipUrl: '/api/v1/payments/pay-1/slip', messageEs: 'ok', messageFr: 'ok', messageEn: 'ok',
  ...over,
});

const licence: BundleInitiateResponse = {
  licenseId: 'lic-1', alreadyComplete: false, licenseStatus: 'open', totalAmount: 350001, amountPaid: 50000,
  amountRemaining: 300001,
  obligations: [
    { id: 'o1', bundleItemId: 'b1', fiscalServiceName: 'A', feeType: 'tesoro', ministryName: 'M', amount: 200000, penaltyAmount: 0, total: 200000, status: 'pending', isPayable: true, dueDate: null, paidAt: null },
    { id: 'o2', bundleItemId: 'b2', fiscalServiceName: 'B', feeType: 'municipal', ministryName: 'M', amount: 150001, penaltyAmount: 0, total: 150001, status: 'pending', isPayable: true, dueDate: null, paidAt: null },
  ],
  company: { id: 'c-1', legalName: 'ACME', taxId: 'T', nif: null, registrationNumber: 'R', commerceType: null, regimenFiscal: 'bundle', zoneCode: null, cityName: null, isVerified: true },
  bundle: { id: 'bu', commerceType: 'x', nameEs: 'x' }, fiscalYear: 2026, currency: 'XAF',
  processingModesAvailable: ['per_line', 'consolidated'],
};

beforeEach(() => {
  Object.values(mockApi).forEach(f => f.mockReset());
  mockSlip.mockReset();
  mockApi.getMyCompanies.mockResolvedValue({ companies: [] });
});

describe('helpers', () => {
  it('splits like the backend: whole francs, remainder on the last tranche', () => {
    expect(splitEqual(5000001, 4)).toEqual([1250000, 1250000, 1250000, 1250001]);
    expect(splitEqual(300001, 3).reduce((a: number, b: number) => a + b, 0)).toBe(300001);
  });

  it('accepts a GQ number with or without +240, like the backend', () => {
    expect(isValidGqPhone('222123456')).toBe(true);
    expect(isValidGqPhone('+240 222 123 456')).toBe(true);
    expect(isValidGqPhone('240222123456')).toBe(true);
    expect(isValidGqPhone('22212345')).toBe(false);
    expect(isValidGqPhone('+33612345678')).toBe(false);
  });

  it('has a trilingual recovery path for every instalment refusal code', () => {
    for (const code of [
      'PLAN_ALREADY_ACTIVE', 'PLAN_NOT_FOUND', 'PLAN_NOT_ACTIVE', 'PLAN_ALREADY_STARTED',
      'PLAN_PAYMENT_IN_PROGRESS', 'INSTALLMENTS_NOT_ELIGIBLE', 'INSTALLMENT_FREQUENCY_UNSUPPORTED',
      'INSTALLMENT_WINDOW_EXCEEDED', 'INVALID_INSTALLMENTS_COUNT', 'AMOUNT_TOO_SMALL',
      'INSTALLMENT_NOT_FOUND', 'INSTALLMENT_NOT_PAYABLE', 'INSTALLMENT_OUT_OF_ORDER',
    ]) {
      const entry = BUNDLE_ERROR_CATALOG[code];
      expect(entry).toBeDefined();
      for (const lang of ['es', 'fr', 'en'] as const) expect(entry.hint?.[lang]).toBeTruthy();
    }
    expect(BUNDLE_ERROR_CATALOG.PLAN_ALREADY_STARTED.cta).toBe('support');
  });
});

describe('InstallmentPlanPicker', () => {
  it('shows the backend schedule for the chosen count when every obligation is covered', () => {
    render(
      <InstallmentPlanPicker options={options().installments} schedule="installments" installmentsCount={3}
        amount={300001} coversAllPayable onScheduleChange={jest.fn()} onCountChange={jest.fn()} locale="fr" />,
    );
    expect(screen.getAllByRole('listitem')).toHaveLength(3);
    expect(screen.getByText(/100\D?001 XAF/)).toBeTruthy();
    expect(screen.queryByText(/Montants indicatifs/)).toBeNull();
  });

  it('re-splits the selected subset and says the amounts are indicative', () => {
    render(
      <InstallmentPlanPicker options={options().installments} schedule="installments" installmentsCount={2}
        amount={150000} coversAllPayable={false} onScheduleChange={jest.fn()} onCountChange={jest.fn()} locale="fr" />,
    );
    expect(screen.getAllByText(/75\D?000 XAF/)).toHaveLength(2);
    expect(screen.getByText(/Montants indicatifs/)).toBeTruthy();
  });

  it('only offers the counts that fit before the deadline', () => {
    const onCount = jest.fn();
    render(
      <InstallmentPlanPicker options={options().installments} schedule="installments" installmentsCount={2}
        amount={300001} coversAllPayable onScheduleChange={jest.fn()} onCountChange={onCount} locale="es" />,
    );
    const counts = screen.getAllByRole('radio').filter(r => /^\d+$/.test(r.textContent ?? ''));
    expect(counts.map(c => c.textContent)).toEqual(['2', '3']);
    fireEvent.click(counts[1]);
    expect(onCount).toHaveBeenCalledWith(3);
  });
});

describe('InstallmentPlanCard', () => {
  it('warns on an overdue tranche and shows progress', () => {
    const p = plan({
      amountPaid: 100000, remaining: 200000, nextInstallmentSeq: 2,
      installments: plan().installments.map(i =>
        i.seq === 1 ? { ...i, status: 'paid' as const, payable: false }
          : i.seq === 2 ? { ...i, status: 'overdue' as const, payable: true } : i),
    });
    render(<InstallmentPlanCard plan={p} locale="fr" />);
    expect(screen.getByRole('alert').textContent).toMatch(/retard/);
    expect(screen.getByText('Payée')).toBeTruthy();
    expect(screen.getByText('En retard')).toBeTruthy();
  });
});

describe('useBundleWizard — payment step', () => {
  async function ready() {
    mockApi.initiate.mockResolvedValue(licence);
    mockApi.getPaymentOptions.mockResolvedValue(options());
    const hook = renderHook(() => useBundleWizard());
    act(() => hook.result.current.selectCompany(licence.company));
    await act(async () => { hook.result.current.goNext(); });
    await waitFor(() => expect(hook.result.current.paymentOptions).not.toBeNull());
    return hook;
  }

  it('uses the remaining due (not the original amount) for the selection', async () => {
    const { result } = await ready();
    expect(result.current.selectedRemaining).toBe(300001);
  });

  it('option 1: creates the plan then pays tranche 1; a retry pays the tranche, never re-creates', async () => {
    const { result } = await ready();
    mockApi.createPaymentPlan.mockResolvedValue(plan());
    mockApi.payInstallment.mockRejectedValueOnce(new Error('network')).mockResolvedValueOnce(payResult({ installmentPlanId: 'plan-1', installmentSeq: 1 }));
    act(() => { result.current.setPaymentSchedule('installments'); });
    act(() => { result.current.setInstallmentsCount(3); result.current.setPaymentMethod('cash'); });
    await act(async () => { await result.current.submitPayment(); });
    expect(mockApi.createPaymentPlan).toHaveBeenCalledWith('lic-1', {
      installmentsCount: 3, processingMode: 'per_line', obligationIds: ['o1', 'o2'],
    });
    expect(mockApi.payInstallment).toHaveBeenLastCalledWith('lic-1', 'plan-1', 1, { paymentMethod: 'cash', phoneNumber: undefined });
    expect(result.current.paymentResult).toBeNull();

    await act(async () => { await result.current.submitPayment(); });
    expect(mockApi.createPaymentPlan).toHaveBeenCalledTimes(1);
    expect(result.current.paymentResult?.installmentSeq).toBe(1);
    expect(mockApi.initiatePayment).not.toHaveBeenCalled();
  });

  it('option 2: pay now goes through the single bundle payment', async () => {
    const { result } = await ready();
    mockApi.initiatePayment.mockResolvedValue(payResult());
    act(() => { result.current.setPaymentMethod('mobile_money'); result.current.setPhoneNumber('222123456'); });
    expect(result.current.paymentSchedule).toBe('full');
    await act(async () => { await result.current.submitPayment(); });
    expect(mockApi.initiatePayment).toHaveBeenCalledWith(expect.objectContaining({
      licenseId: 'lic-1', paymentMethod: 'mobile_money', phoneNumber: '222123456', selectedObligationIds: ['o1', 'o2'],
    }));
    expect(mockApi.createPaymentPlan).not.toHaveBeenCalled();
  });

  it('an active plan makes the step pay its next tranche', async () => {
    mockApi.initiate.mockResolvedValue(licence);
    mockApi.getPaymentOptions.mockResolvedValue(options({ activePlan: plan({ nextInstallmentSeq: 2 }) }));
    const { result } = renderHook(() => useBundleWizard());
    act(() => result.current.selectCompany(licence.company));
    await act(async () => { result.current.goNext(); });
    await waitFor(() => expect(result.current.activePlan).not.toBeNull());
    mockApi.payInstallment.mockResolvedValue(payResult({ installmentSeq: 2 }));
    act(() => { result.current.setPaymentMethod('cash'); });
    await act(async () => { await result.current.submitPayment(); });
    expect(mockApi.payInstallment).toHaveBeenCalledWith('lic-1', 'plan-1', 2, { paymentMethod: 'cash', phoneNumber: undefined });
  });

  it('keeps paying now possible when the options cannot be loaded', async () => {
    mockApi.initiate.mockResolvedValue(licence);
    mockApi.getPaymentOptions.mockRejectedValue(new Error('down'));
    const { result } = renderHook(() => useBundleWizard());
    act(() => result.current.selectCompany(licence.company));
    await act(async () => { result.current.goNext(); });
    await waitFor(() => expect(result.current.paymentOptionsUnavailable).toBe(true));
    expect(result.current.selectedRemaining).toBe(350001);
  });
});

describe('BundleConfirmationStep', () => {
  it('shows the single reference, collector, allocation and downloads the slip', async () => {
    mockSlip.mockResolvedValue(undefined);
    const wizard = { paymentResult: payResult(), activePlan: null, selectedCompany: licence.company } as unknown as UseBundleWizardReturn;
    render(<BundleConfirmationStep wizard={wizard} locale="fr" />);
    expect(screen.getByText('CSH-2026-000042')).toBeTruthy();
    expect(screen.getByText('TESORO', { selector: 'span.font-medium' })).toBeTruthy();
    expect(screen.getByText(/AYUNTAMIENTO/)).toBeTruthy();
    fireEvent.click(screen.getByRole('button', { name: /justificatif/ }));
    await waitFor(() => expect(mockSlip).toHaveBeenCalledWith('pay-1', 'CSH-2026-000042'));
  });

  it('has no mockSlip for an online payment', () => {
    const wizard = { paymentResult: payResult({ slipUrl: null }), activePlan: null, selectedCompany: null } as unknown as UseBundleWizardReturn;
    render(<BundleConfirmationStep wizard={wizard} locale="es" />);
    expect(screen.queryByRole('button', { name: /comprobante/ })).toBeNull();
  });
});

describe('LicencePlanPanel (company page)', () => {
  function renderPanel() {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return render(
      <NextIntlClientProvider locale="fr" messages={fr as unknown as AbstractIntlMessages}>
        <QueryClientProvider client={qc}>
          <LicencePlanPanel licenseId="lic-1" companyId="c-1" locale="fr" />
        </QueryClientProvider>
      </NextIntlClientProvider>,
    );
  }

  it('pays the next tranche in cash and offers the slip', async () => {
    mockApi.getPaymentOptions.mockResolvedValue(options({ activePlan: plan() }));
    mockApi.payInstallment.mockResolvedValue(payResult({ installmentSeq: 1 }));
    renderPanel();
    await screen.findByText(/Plan de paiement échelonné/);
    fireEvent.click(screen.getByRole('radio', { name: /guichet/ }));
    fireEvent.click(screen.getByRole('button', { name: /Payer l'échéance 1\/3/ }));
    await screen.findByText('CSH-2026-000042');
    expect(mockApi.payInstallment).toHaveBeenCalledWith('lic-1', 'plan-1', 1, { paymentMethod: 'cash', phoneNumber: undefined });
    expect(screen.getByRole('button', { name: /Justificatif/ })).toBeTruthy();
  });

  it('cancels a plan without payment after an explicit confirmation', async () => {
    mockApi.getPaymentOptions.mockResolvedValue(options({ activePlan: plan() }));
    mockApi.cancelPaymentPlan.mockResolvedValue(plan({ status: 'cancelled' }));
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: /Annuler le plan/ }));
    expect(mockApi.cancelPaymentPlan).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole('button', { name: /Confirmer/ }));
    await waitFor(() => expect(mockApi.cancelPaymentPlan).toHaveBeenCalledWith('lic-1', 'plan-1'));
  });

  it('hides cancel once a tranche is paid (supervisor only)', async () => {
    const p = plan({
      amountPaid: 100000, nextInstallmentSeq: 2,
      installments: plan().installments.map(i => (i.seq === 1 ? { ...i, status: 'paid' as const, payable: false } : i)),
    });
    mockApi.getPaymentOptions.mockResolvedValue(options({ activePlan: p }));
    renderPanel();
    await screen.findByRole('button', { name: /Payer l'échéance 2\/3/ });
    expect(screen.queryByRole('button', { name: /Annuler le plan/ })).toBeNull();
  });

  it('says when the options cannot be loaded and retries on demand', async () => {
    mockApi.getPaymentOptions.mockRejectedValueOnce(new Error('down')).mockResolvedValueOnce(options());
    renderPanel();
    fireEvent.click(await screen.findByRole('button', { name: /Réessayer/ }));
    await screen.findByRole('link', { name: /Choisir/ });
    expect(mockApi.getPaymentOptions).toHaveBeenCalledTimes(2);
  });

  it('renders nothing when there is no plan and none is possible', async () => {
    mockApi.getPaymentOptions.mockResolvedValue(options({
      installments: { ...options().installments, eligible: false, reason: 'INSTALLMENTS_NOT_ELIGIBLE', allowedCounts: [] },
    }));
    const { container } = renderPanel();
    await waitFor(() => expect(mockApi.getPaymentOptions).toHaveBeenCalled());
    await waitFor(() => expect(container.textContent).toBe(''));
  });

  it('offers the wizard when instalments are possible and no plan exists', async () => {
    mockApi.getPaymentOptions.mockResolvedValue(options());
    renderPanel();
    const link = await screen.findByRole('link', { name: /Choisir/ });
    expect(link.getAttribute('href')).toBe('/fr/dashboard/bundle-payment?companyId=c-1');
  });
});

describe('licence payment methods from payment-options (F6b)', () => {
  it('offers only the methods of the list, cash alone without it', () => {
    expect(offeredLicenceMethods(walletMethods())).toEqual(['mobile_money', 'cash']);
    expect(offeredLicenceMethods([method('cash')])).toEqual(['cash']);
    expect(offeredLicenceMethods(undefined)).toEqual(['cash']);
    expect(canSubmitMethod('mobile_money', '222123456', undefined, null)).toBe(false);
    expect(canSubmitMethod('cash', '', undefined, null)).toBe(true);
  });

  it('offers every routed electronic method (card / bank transfer redirect included), not check', () => {
    const redirect = { code: 'BANGE', name: 'BANGE', flow: 'redirect' as const, pushTimeoutSeconds: null };
    const list = [
      method('card', { requiresRedirect: true, providers: [redirect] }),
      method('check'),
      method('bank_transfer', { requiresRedirect: true, providers: [redirect] }),
      ...walletMethods(),
    ];
    expect(offeredLicenceMethods(list)).toEqual(['mobile_money', 'card', 'bank_transfer', 'cash']);
    // A redirect method needs neither wallet choice nor phone
    expect(canSubmitMethod('card', '', list, null)).toBe(true);
    expect(paymentExtras('card', '+240 222 123 456', list, 'BANGE')).toEqual({});
    // Not in the list → not payable
    expect(canSubmitMethod('card', '', walletMethods(), null)).toBe(false);
  });

  it('requires a wallet when several serve mobile money and sends provider_code + phone', () => {
    const methods = walletMethods();
    expect(canSubmitMethod('mobile_money', '222123456', methods, null)).toBe(false);
    expect(canSubmitMethod('mobile_money', '123', methods, 'MUNI_DINERO')).toBe(false);
    expect(canSubmitMethod('mobile_money', '222123456', methods, 'MUNI_DINERO')).toBe(true);
    expect(paymentExtras('mobile_money', '222123456', methods, 'MUNI_DINERO')).toEqual({ phoneNumber: '222123456', providerCode: 'MUNI_DINERO' });
    expect(paymentExtras('cash', '222123456', methods, 'MUNI_DINERO')).toEqual({});
  });

  it('no phone when the only wallet is payer-initiated', () => {
    const methods = [method('mobile_money', { providers: [{ code: 'GETESA_MONEY', name: 'GETESA Money', flow: 'payer_initiated', pushTimeoutSeconds: null }] })];
    expect(canSubmitMethod('mobile_money', '', methods, null)).toBe(true);
    expect(paymentExtras('mobile_money', '222123456', methods, null)).toEqual({});
  });

  it('pays a tranche with the chosen wallet from the company page', async () => {
    mockApi.getPaymentOptions.mockResolvedValue(options({ activePlan: plan(), paymentMethods: walletMethods() }));
    mockApi.payInstallment.mockResolvedValue(payResult({ installmentSeq: 1 }));
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <NextIntlClientProvider locale="fr" messages={fr as unknown as AbstractIntlMessages}>
        <QueryClientProvider client={qc}>
          <LicencePlanPanel licenseId="lic-1" companyId="c-1" locale="fr" />
        </QueryClientProvider>
      </NextIntlClientProvider>,
    );
    fireEvent.click(await screen.findByRole('radio', { name: /Mobile Money/ }));
    const payBtn = screen.getByRole('button', { name: /Payer l'échéance 1\/3/ });
    expect((payBtn as HTMLButtonElement).disabled).toBe(true);
    fireEvent.click(screen.getByRole('radio', { name: /Muni Dinero/ }));
    fireEvent.change(screen.getByLabelText(fr.paymentFlow.phoneLabel), { target: { value: '+240 222 123 456' } });
    expect((payBtn as HTMLButtonElement).disabled).toBe(false);
    fireEvent.click(payBtn);
    await waitFor(() => expect(mockApi.payInstallment).toHaveBeenCalledWith('lic-1', 'plan-1', 1, {
      paymentMethod: 'mobile_money', phoneNumber: '+240 222 123 456', providerCode: 'MUNI_DINERO',
    }));
  });
});
