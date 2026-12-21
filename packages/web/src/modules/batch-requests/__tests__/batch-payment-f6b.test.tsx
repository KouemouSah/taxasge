/**
 * Phase F6b — batch payment on the routed method list.
 * prepare-payment returns `payment_methods` as method objects (same shape as
 * service requests / licences): wallet choice → provider_code, phone only
 * when a push_request wallet serves the method, nothing electronic when the
 * list is missing; submit routing refusals (422/409 detail.code) are mapped.
 */
import { describe, it, expect, jest, beforeEach } from '@jest/globals'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import type { AbstractIntlMessages } from 'next-intl'
import fr from '../../../../messages/fr.json'
import { toApiError } from '../services/batch-api'
import { transformPreparePayment } from '../types'
import type { BackendPreparePaymentResponse, PreparePaymentResult } from '../types'
import type { BackendCitizenPaymentMethod } from '@/modules/payments/types/routing'
import { BatchPayment } from '../components/steps/BatchPayment'
import type { UseBatchSessionReturn } from '../hooks/useBatchSession'

const backendMethod = (code: string, over: Partial<BackendCitizenPaymentMethod> = {}): BackendCitizenPaymentMethod => ({
  code, label_es: `${code}-es`, label_fr: `${code}-fr`, label_en: `${code}-en`,
  processor_type: code === 'cash' ? 'manual' : 'gateway_api',
  requires_phone: false, requires_redirect: false, requires_agent_validation: code === 'cash',
  providers: [], requires_provider_choice: false, ...over,
})

const walletList = (): BackendCitizenPaymentMethod[] => [
  backendMethod('mobile_money', {
    requires_phone: true, requires_provider_choice: true,
    providers: [
      { code: 'MUNI_DINERO', name: 'Muni Dinero', flow: 'push_request', push_timeout_seconds: 120 },
      { code: 'GETESA_MONEY', name: 'GETESA Money', flow: 'payer_initiated', push_timeout_seconds: null },
    ],
  }),
  backendMethod('cash'),
]

const prepare = (methods?: BackendCitizenPaymentMethod[]): BackendPreparePaymentResponse => ({
  ready_count: 2, excluded_count: 0, ready_beneficiaries: [], excluded_beneficiaries: [],
  per_item_amount: 5000, total_amount: 10000, currency: 'XAF',
  ...(methods ? { payment_methods: methods } : {}),
})

describe('transformPreparePayment (F6b)', () => {
  it('maps the routed method objects (providers included)', () => {
    const r = transformPreparePayment(prepare(walletList()))
    expect(r.paymentMethods.map((m) => m.code)).toEqual(['mobile_money', 'cash'])
    expect(r.paymentMethods[0]).toMatchObject({
      labelFr: 'mobile_money-fr', requiresPhone: true, requiresProviderChoice: true,
    })
    expect(r.paymentMethods[0].providers[1]).toEqual({
      code: 'GETESA_MONEY', name: 'GETESA Money', flow: 'payer_initiated', pushTimeoutSeconds: null,
    })
  })

  it('offers nothing when the list is missing or malformed', () => {
    expect(transformPreparePayment(prepare()).paymentMethods).toEqual([])
    const bad = { ...prepare(), payment_methods: ['mobile_money'] } as unknown as BackendPreparePaymentResponse
    expect(transformPreparePayment(bad).paymentMethods).toEqual([])
  })
})

describe('toApiError — submit routing refusals', () => {
  const res = (status: number, body: unknown) =>
    ({ status, json: async () => body }) as unknown as Response

  it('keeps detail.code for 422 / 409 object details', async () => {
    const e422 = await toApiError(res(422, { detail: { message: 'Invalid phone', code: 'PHONE_INVALID' } }))
    expect(e422).toMatchObject({ message: 'Invalid phone', code: 'PHONE_INVALID', status: 422 })
    const e409 = await toApiError(res(409, { detail: { message: 'x', code: 'PROVIDER_NOT_AVAILABLE' } }))
    expect(e409.code).toBe('PROVIDER_NOT_AVAILABLE')
  })

  it('handles string details and unreadable bodies', async () => {
    const s = await toApiError(res(404, { detail: 'Lote no encontrado' }))
    expect(s.message).toBe('Lote no encontrado')
    expect(s.code).toBeUndefined()
    const broken = await toApiError({ status: 500, json: async () => { throw new Error('nope') } } as unknown as Response)
    expect(broken.message).toBe('HTTP 500')
  })
})

describe('BatchPayment (F6b)', () => {
  const submitBatch = jest.fn<UseBatchSessionReturn['submitBatch']>()

  const renderStep = (result: PreparePaymentResult) => {
    const hook = {
      isLoading: false, isSaving: false, isExpired: false,
      preparePaymentResult: result,
      preparePayment: jest.fn(async () => undefined),
      submitBatch,
      goBack: jest.fn(),
    } as unknown as UseBatchSessionReturn
    return render(
      <NextIntlClientProvider locale="fr" messages={fr as unknown as AbstractIntlMessages}>
        <BatchPayment hook={hook} onSuccess={jest.fn()} />
      </NextIntlClientProvider>,
    )
  }
  const payButton = () => screen.getByRole('button', { name: /Payer$|Payer\b/ })

  beforeEach(() => {
    submitBatch.mockReset()
  })

  it('requires a wallet + phone and sends provider_code with the phone', async () => {
    submitBatch.mockResolvedValue({ ok: false, message: 'x', code: 'PHONE_INVALID' })
    renderStep(transformPreparePayment(prepare(walletList())))

    fireEvent.click(screen.getByRole('button', { name: /Mobile Money/ }))
    expect(screen.getByRole('radiogroup', { name: fr.paymentFlow.walletLabel })).toBeTruthy()
    expect((payButton() as HTMLButtonElement).disabled).toBe(true)

    fireEvent.click(screen.getByLabelText(/Muni Dinero/))
    fireEvent.change(screen.getByLabelText(fr.paymentFlow.phoneLabel), { target: { value: '+240 222 123 456' } })
    expect((payButton() as HTMLButtonElement).disabled).toBe(false)

    await act(async () => {
      fireEvent.click(payButton())
    })
    expect(submitBatch).toHaveBeenCalledWith({
      paymentMethod: 'mobile_money', phoneNumber: '+240 222 123 456', providerCode: 'MUNI_DINERO',
    })
    // 422 PHONE_INVALID → translated routing message
    expect(screen.getByText(fr.paymentFlow.errors.PHONE_INVALID)).toBeTruthy()
  })

  it('offers no electronic method when prepare-payment sent no list', () => {
    renderStep(transformPreparePayment(prepare()))
    expect(screen.queryByRole('button', { name: /Mobile Money/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /Espèces/ })).toBeNull()
    expect((payButton() as HTMLButtonElement).disabled).toBe(true)
  })

  it('cash needs neither wallet nor phone', async () => {
    submitBatch.mockResolvedValue({ ok: false, message: 'Erreur', code: null })
    renderStep(transformPreparePayment(prepare(walletList())))
    fireEvent.click(screen.getByRole('button', { name: /Espèces/ }))
    expect(screen.queryByLabelText(fr.paymentFlow.phoneLabel)).toBeNull()
    await act(async () => {
      fireEvent.click(payButton())
    })
    expect(submitBatch).toHaveBeenCalledWith({ paymentMethod: 'cash', phoneNumber: undefined, providerCode: undefined })
  })
})
