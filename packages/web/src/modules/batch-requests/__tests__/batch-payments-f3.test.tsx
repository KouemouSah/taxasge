/**
 * Phase F3 — batch payment debts (web).
 * - free batch: no method is sent, success is shown, failure is shown;
 * - wallet submit lands on the batch page (no request-level waiting URL);
 * - batch payment panel: polls GET .../payment-status, shows the server
 *   instructions, offers "pay again" on PAYMENT_FAILED (retry-payment);
 * - transforms + PAYMENT_FAILED status colour on semantic tokens.
 */
import { describe, it, expect, jest, beforeEach, afterEach } from '@jest/globals'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import type { AbstractIntlMessages } from 'next-intl'
import { toast } from 'sonner'
import fr from '../../../../messages/fr.json'
import en from '../../../../messages/en.json'
import es from '../../../../messages/es.json'
import { batchApi } from '../services/batch-api'
import {
  BatchStatus,
  getBatchStatusColor,
  toBackendRetryPayment,
  toBackendSubmit,
  transformBatchPaymentStatus,
  transformPreparePayment,
} from '../types'
import type { BackendBatchPaymentStatus, BatchPaymentStatus, PreparePaymentResult, SubmitResult } from '../types'
import type { BackendCitizenPaymentMethod } from '@/modules/payments/types/routing'
import { WAIT_STORAGE_PREFIX } from '@/modules/payments/utils/payment-flow'
import { batchPollOutcome } from '../utils/batch-payment-poll'
import { BatchPayment } from '../components/steps/BatchPayment'
import { BatchPaymentPanel } from '../components/BatchPaymentPanel'
import type { UseBatchSessionReturn } from '../hooks/useBatchSession'

const messages = fr as unknown as AbstractIntlMessages
const BATCH = 'b-123'

const backendMethod = (code: string, over: Partial<BackendCitizenPaymentMethod> = {}): BackendCitizenPaymentMethod => ({
  code, label_es: `${code}-es`, label_fr: `${code}-fr`, label_en: `${code}-en`,
  processor_type: code === 'cash' ? 'manual' : 'gateway_api',
  requires_phone: false, requires_redirect: false, requires_agent_validation: code === 'cash',
  providers: [], requires_provider_choice: false, ...over,
})

const rawStatus = (over: Partial<BackendBatchPaymentStatus> = {}): BackendBatchPaymentStatus => ({
  batch_id: BATCH, batch_status: 'PAYMENT_PENDING', status: 'processing', paid: false,
  last_payment_status: 'processing', payment_method: 'mobile_money', gateway_flow: 'payer_initiated',
  expires_at: null, amount: '30000', currency: 'XAF',
  instructions: { flow: 'payer_initiated', merchant_code: 'TESORO01', payment_reference: 'BATCH-1-ABCD', ussd_code: null },
  can_retry: false, payment_methods: [], ...over,
})

const submitResult = (over: Partial<SubmitResult> = {}): SubmitResult =>
  ({
    batchId: BATCH, batchReference: 'LOT-1', status: 'PAYMENT_PENDING', serviceRequestsCreated: 2,
    totalAmount: 30000, currency: 'XAF', paymentType: 'mobile_money', actionType: 'payer_instructions',
    serviceRequestIds: ['sr-1', 'sr-2'], instructions: null, ...over,
  }) as SubmitResult

// ---------------------------------------------------------------- contracts
describe('F3 contracts', () => {
  it('free batch submit sends no payment_method', () => {
    expect(toBackendSubmit({})).not.toHaveProperty('payment_method')
    expect(toBackendSubmit({ paymentMethod: 'cash' })).toMatchObject({ payment_method: 'cash' })
  })

  it('retry body carries only what is set', () => {
    expect(toBackendRetryPayment({ paymentMethod: 'cash' })).toEqual({ payment_method: 'cash' })
    expect(toBackendRetryPayment({ paymentMethod: 'mobile_money', phoneNumber: '+240222', providerCode: 'MUNI_DINERO' }))
      .toEqual({ payment_method: 'mobile_money', phone_number: '+240222', provider_code: 'MUNI_DINERO' })
  })

  it('maps the payment status (amount, flow, methods, instructions)', () => {
    const s = transformBatchPaymentStatus(rawStatus({
      batch_status: 'PAYMENT_FAILED', can_retry: true, gateway_flow: 'weird',
      payment_methods: [backendMethod('cash')],
    }))
    expect(s).toMatchObject({ batchStatus: BatchStatus.PAYMENT_FAILED, amount: 30000, canRetry: true, gatewayFlow: null })
    expect(s.paymentMethods.map((m) => m.code)).toEqual(['cash'])
    expect(s.instructions?.merchantCode).toBe('TESORO01')
    expect(transformBatchPaymentStatus(rawStatus({ amount: null, instructions: null })).amount).toBeNull()
  })

  it('PAYMENT_FAILED uses semantic tokens and is translated in the 3 locales', () => {
    expect(getBatchStatusColor(BatchStatus.PAYMENT_FAILED)).toBe('bg-destructive-subtle text-destructive-subtle-foreground')
    for (const m of [fr, en, es]) {
      expect(m.batch.status.PAYMENT_FAILED).toBeTruthy()
      expect(Object.keys(m.batch.paymentStatus).sort()).toEqual(Object.keys(fr.batch.paymentStatus).sort())
      expect(m.batch.payment.freeSubmitted).toBeTruthy()
      expect(m.batch.payment.tariffNotConfigured).toBeTruthy()
    }
  })
})

describe('batchPollOutcome', () => {
  const st = (over: Partial<BatchPaymentStatus> = {}): BatchPaymentStatus => ({
    ...transformBatchPaymentStatus(rawStatus()), ...over,
  })
  const ctx = (over = {}) => ({ attempt: 1, now: 1_000_000, startedAt: 1_000_000, expiresAt: null, ...over })

  it('failed batch → failed, cancelled request → expired', () => {
    expect(batchPollOutcome(st({ batchStatus: BatchStatus.PAYMENT_FAILED, lastPaymentStatus: 'failed' }), ctx())).toBe('failed')
    expect(batchPollOutcome(st({ batchStatus: BatchStatus.PAYMENT_FAILED, lastPaymentStatus: 'cancelled' }), ctx())).toBe('expired')
  })

  it('paid → success', () => {
    expect(batchPollOutcome(st({ paid: true, status: 'completed', batchStatus: BatchStatus.PAID }), ctx())).toBe('success')
  })

  it('keeps waiting without deadline until the 30-min cap', () => {
    expect(batchPollOutcome(st(), ctx({ attempt: 500 }))).toBe('continue')
    expect(batchPollOutcome(st(), ctx({ now: 1_000_000 + 30 * 60_000 }))).toBe('timeout')
  })

  it('stops 15 s after a phone deadline', () => {
    const exp = new Date(1_000_000).toISOString()
    expect(batchPollOutcome(st({ expiresAt: exp }), ctx({ now: 1_000_000 + 14_000 }))).toBe('continue')
    expect(batchPollOutcome(st({ expiresAt: exp }), ctx({ now: 1_000_000 + 16_000 }))).toBe('timeout')
  })
})

// ---------------------------------------------------------------- submit step
describe('BatchPayment (F3)', () => {
  const submitBatch = jest.fn<UseBatchSessionReturn['submitBatch']>()
  const onSuccess = jest.fn()

  const renderStep = (result: PreparePaymentResult) => {
    const hook = {
      isLoading: false, isSaving: false, isExpired: false,
      preparePaymentResult: result,
      preparePayment: jest.fn(async () => undefined),
      submitBatch,
      goBack: jest.fn(),
    } as unknown as UseBatchSessionReturn
    return render(
      <NextIntlClientProvider locale="fr" messages={messages}>
        <BatchPayment hook={hook} onSuccess={onSuccess} />
      </NextIntlClientProvider>,
    )
  }
  const free = () => transformPreparePayment({
    ready_count: 2, excluded_count: 0, ready_beneficiaries: [], excluded_beneficiaries: [],
    per_item_amount: 0, total_amount: 0, currency: 'XAF', payment_methods: [backendMethod('cash')],
  })
  const sendButton = () => screen.getByRole('button', { name: new RegExp(fr.batch.payment.sendRequests) })

  beforeEach(() => {
    submitBatch.mockReset()
    onSuccess.mockReset()
    window.sessionStorage.clear()
  })
  afterEach(() => {
    jest.restoreAllMocks()
  })

  it('free batch is sent without method and shows success', async () => {
    const ok = jest.spyOn(toast, 'success').mockImplementation(() => 1)
    submitBatch.mockResolvedValue({ ok: true, result: submitResult({ actionType: 'none', totalAmount: 0 }) })
    renderStep(free())
    expect((sendButton() as HTMLButtonElement).disabled).toBe(false)
    await act(async () => {
      fireEvent.click(sendButton())
    })
    expect(submitBatch).toHaveBeenCalledWith({})
    expect(ok).toHaveBeenCalledWith(fr.batch.payment.freeSubmitted)
    expect(onSuccess).toHaveBeenCalledWith(BATCH)
  })

  it('free batch failure is shown, never a silent no-op', async () => {
    submitBatch.mockResolvedValue({ ok: false, message: null, code: null })
    renderStep(free())
    await act(async () => {
      fireEvent.click(sendButton())
    })
    expect(screen.getByText(fr.batch.payment.submitError)).toBeTruthy()
    expect(onSuccess).not.toHaveBeenCalled()
    // no "switch to cash" for a batch that has nothing to pay
    expect(screen.queryByRole('button', { name: new RegExp(fr.batch.payment.switchToCash) })).toBeNull()
  })

  it('free batch whose tariff is not configured shows the translated refusal', async () => {
    submitBatch.mockResolvedValue({ ok: false, message: 'La tarifa de este trámite…', code: 'TARIFF_NOT_CONFIGURED' })
    renderStep(free())
    await act(async () => {
      fireEvent.click(sendButton())
    })
    expect(screen.getByText(fr.batch.payment.tariffNotConfigured)).toBeTruthy()
    expect(onSuccess).not.toHaveBeenCalled()
  })

  it('wallet submit goes to the batch page with only the masked phone stored', async () => {
    submitBatch.mockResolvedValue({
      ok: true,
      result: submitResult({
        actionType: 'wait_confirmation',
        instructions: { flow: 'push_request', payerPhoneMasked: '+240*****3456' } as SubmitResult['instructions'],
      }),
    })
    renderStep(transformPreparePayment({
      ready_count: 2, excluded_count: 0, ready_beneficiaries: [], excluded_beneficiaries: [],
      per_item_amount: 5000, total_amount: 10000, currency: 'XAF',
      payment_methods: [backendMethod('mobile_money', {
        requires_phone: true, providers: [{ code: 'MUNI_DINERO', name: 'Muni Dinero', flow: 'push_request', push_timeout_seconds: 120 }],
      })],
    }))
    fireEvent.click(screen.getByRole('button', { name: /Mobile Money/ }))
    fireEvent.change(screen.getByLabelText(fr.paymentFlow.phoneLabel), { target: { value: '+240 222 123 456' } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Payer/ }))
    })
    expect(onSuccess).toHaveBeenCalledWith(BATCH, undefined)
    expect(window.sessionStorage.getItem(`${WAIT_STORAGE_PREFIX}${BATCH}`)).toBe('+240*****3456')
  })
})

// ---------------------------------------------------------------- panel
describe('BatchPaymentPanel', () => {
  const onSettled = jest.fn()

  const renderPanel = (status = BatchStatus.PAYMENT_PENDING) =>
    render(
      <NextIntlClientProvider locale="fr" messages={messages}>
        <BatchPaymentPanel batchId={BATCH} batchStatus={status} onSettled={onSettled} />
      </NextIntlClientProvider>,
    )

  beforeEach(() => {
    jest.useFakeTimers()
    onSettled.mockReset()
    window.sessionStorage.clear()
  })
  afterEach(() => {
    jest.useRealTimers()
    jest.restoreAllMocks()
  })

  it('shows the server instructions while waiting, then reloads once paid', async () => {
    const get = jest.spyOn(batchApi, 'getPaymentStatus')
      .mockResolvedValueOnce(transformBatchPaymentStatus(rawStatus()))
      .mockResolvedValueOnce(transformBatchPaymentStatus(rawStatus({
        batch_status: 'PAID', status: 'completed', paid: true, last_payment_status: 'completed', instructions: null,
      })))
    jest.spyOn(toast, 'success').mockImplementation(() => 1)
    renderPanel()
    await act(async () => {
      await Promise.resolve()
    })
    expect(screen.getByText('TESORO01')).toBeTruthy()
    expect(screen.getByText('BATCH-1-ABCD')).toBeTruthy()
    expect(onSettled).not.toHaveBeenCalled()

    await act(async () => {
      jest.advanceTimersByTime(3_000)
      await Promise.resolve()
    })
    expect(get).toHaveBeenCalledTimes(2)
    expect(get).toHaveBeenCalledWith(BATCH)
    expect(onSettled).toHaveBeenCalledTimes(1)
  })

  it('failed batch offers pay again and calls retry-payment', async () => {
    jest.spyOn(batchApi, 'getPaymentStatus').mockResolvedValue(transformBatchPaymentStatus(rawStatus({
      batch_status: 'PAYMENT_FAILED', status: 'failed', last_payment_status: 'failed', instructions: null,
      can_retry: true, payment_methods: [backendMethod('cash')],
    })))
    const retry = jest.spyOn(batchApi, 'retryPayment').mockResolvedValue(submitResult({ actionType: 'agent_validation_cash' }))
    jest.spyOn(toast, 'success').mockImplementation(() => 1)
    renderPanel(BatchStatus.PAYMENT_FAILED)
    await act(async () => {
      await Promise.resolve()
    })
    expect(screen.getByText(fr.batch.paymentStatus.failedHint)).toBeTruthy()
    const payAgain = screen.getByRole('button', { name: /Payer à nouveau/ })
    expect((payAgain as HTMLButtonElement).disabled).toBe(true)

    fireEvent.click(screen.getByRole('button', { name: 'cash-fr' }))
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Payer à nouveau/ }))
    })
    expect(retry).toHaveBeenCalledWith(BATCH, { paymentMethod: 'cash', phoneNumber: undefined, providerCode: undefined })
    expect(onSettled).toHaveBeenCalledTimes(1)
  })

  it('a routing refusal on retry is shown translated', async () => {
    jest.spyOn(batchApi, 'getPaymentStatus').mockResolvedValue(transformBatchPaymentStatus(rawStatus({
      batch_status: 'PAYMENT_FAILED', status: 'cancelled', last_payment_status: 'cancelled', instructions: null,
      can_retry: true, payment_methods: [backendMethod('cash')],
    })))
    jest.spyOn(batchApi, 'retryPayment').mockRejectedValue(
      Object.assign(new Error('x'), { code: 'METHOD_NOT_AVAILABLE', status: 409 }),
    )
    renderPanel(BatchStatus.PAYMENT_FAILED)
    await act(async () => {
      await Promise.resolve()
    })
    expect(screen.getByText(fr.paymentResult.expired)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'cash-fr' }))
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /Payer à nouveau/ }))
    })
    expect(screen.getByText(fr.paymentFlow.errors.METHOD_NOT_AVAILABLE)).toBeTruthy()
    expect(onSettled).not.toHaveBeenCalled()
  })

  it('no routed method → says so instead of an empty form', async () => {
    jest.spyOn(batchApi, 'getPaymentStatus').mockResolvedValue(transformBatchPaymentStatus(rawStatus({
      batch_status: 'PAYMENT_FAILED', status: 'failed', last_payment_status: 'failed', instructions: null,
      can_retry: true, payment_methods: [],
    })))
    renderPanel(BatchStatus.PAYMENT_FAILED)
    await act(async () => {
      await Promise.resolve()
    })
    expect(screen.getByText(fr.batch.paymentStatus.noMethod)).toBeTruthy()
  })
})
