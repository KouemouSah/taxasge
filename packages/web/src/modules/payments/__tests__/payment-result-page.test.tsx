/**
 * Phase F6b — payment result / waiting screen.
 * Security: merchant code / reference / USSD come only from the status poll,
 * never from the URL (a crafted link must not display an attacker's code).
 */
import { describe, it, expect, jest, beforeEach, afterEach } from '@jest/globals'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { NextIntlClientProvider } from 'next-intl'
import type { AbstractIntlMessages } from 'next-intl'
import es from '../../../../messages/es.json'

const REQ = '0b5f1c3e-8a2d-4c1b-9e7f-1234567890ab'
let search = new URLSearchParams()
const push = jest.fn()
jest.mock('next/navigation', () => ({
  useParams: () => ({ id: REQ, locale: 'es' }),
  useRouter: () => ({ push }),
  useSearchParams: () => search,
}))

type Status = Record<string, unknown>
const checkPaymentStatus = jest.fn<(id: string) => Promise<Status>>()
jest.mock('@/modules/service-requests/services/api', () => ({
  serviceRequestsApi: { checkPaymentStatus: (id: string) => checkPaymentStatus(id) },
}))

// The suite's SWC transform does not hoist jest.mock above ES imports.
/* eslint-disable @typescript-eslint/no-var-requires */
const PaymentResultPage = require('@/app/[locale]/(dashboard)/dashboard/service-requests/[id]/payment/result/page').default
/* eslint-enable @typescript-eslint/no-var-requires */

const base: Status = {
  status: 'pending', paid: false, paymentId: 'p1', amount: 5000, currency: 'XAF', paymentMethod: 'mobile_money',
  completedAt: null, lastPaymentStatus: 'pending', gatewayFlow: 'payer_initiated', expiresAt: null, instructions: null,
}

function renderPage(query: string) {
  search = new URLSearchParams(query)
  return render(
    <NextIntlClientProvider locale="es" messages={es as unknown as AbstractIntlMessages}>
      <PaymentResultPage />
    </NextIntlClientProvider>,
  )
}

async function poll() {
  await act(async () => {
    jest.advanceTimersByTime(2100)
  })
}

beforeEach(() => {
  jest.useFakeTimers()
  checkPaymentStatus.mockReset()
  push.mockReset()
  window.sessionStorage.clear()
})
afterEach(() => {
  jest.useRealTimers()
})

describe('payment result — payer-initiated wallet', () => {
  it('ignores merchant / ussd / ref given in the URL and shows the generic waiting state', async () => {
    checkPaymentStatus.mockResolvedValue({ ...base })
    renderPage('flow=payer_initiated&merchant=ATTACKER&ussd=*999%23&ref=EVIL')
    await poll()
    expect(screen.queryByText('ATTACKER')).toBeNull()
    expect(screen.queryByText('EVIL')).toBeNull()
    expect(screen.queryByText('*999#')).toBeNull()
    expect(screen.queryByText(es.paymentResult.merchantCode)).toBeNull()
    expect(screen.getByRole('heading', { name: es.paymentResult.waiting })).toBeTruthy()
  })

  it('shows the codes sent by the server (status poll) with copy buttons', async () => {
    checkPaymentStatus.mockResolvedValue({
      ...base,
      instructions: { flow: 'payer_initiated', paymentReference: 'REF-42', payerPhoneMasked: null, merchantCode: '778899', ussdCode: '*144#' },
    })
    renderPage('flow=payer_initiated&merchant=ATTACKER')
    await poll()
    expect(screen.getByText('778899')).toBeTruthy()
    expect(screen.getByText('REF-42')).toBeTruthy()
    expect(screen.getByText('*144#')).toBeTruthy()
    expect(screen.queryByText('ATTACKER')).toBeNull()
    expect(screen.getByRole('heading', { name: es.paymentResult.payerTitle })).toBeTruthy()
    expect(screen.getAllByRole('button', { name: /Copiar/ })).toHaveLength(3)
  })
})

describe('payment result — phone approval', () => {
  it('shows the masked phone and a countdown, then "expired" with Try again on cancellation', async () => {
    window.sessionStorage.setItem(`payment-wait:${REQ}`, '+240*****3456')
    const expiresAt = new Date(Date.now() + 120_000).toISOString()
    checkPaymentStatus
      .mockResolvedValueOnce({ ...base, gatewayFlow: 'push_request', expiresAt })
      .mockResolvedValue({ ...base, gatewayFlow: 'push_request', expiresAt, lastPaymentStatus: 'cancelled' })
    renderPage(`flow=push_request&back=${encodeURIComponent(`/es/dashboard/empresas/${REQ}`)}`)
    await poll()
    expect(screen.getByText(/\+240\*{5}3456/)).toBeTruthy()
    expect(screen.getByRole('timer').textContent).toMatch(/\d:\d\d/)

    await act(async () => {
      jest.advanceTimersByTime(3100)
    })
    expect(screen.getByRole('heading', { name: es.paymentResult.expired })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: es.paymentResult.tryAgain }))
    expect(push).toHaveBeenCalledWith(`/es/dashboard/empresas/${REQ}`)
    expect(window.sessionStorage.getItem(`payment-wait:${REQ}`)).toBeNull()
  })

  it('keeps polling past 60 s while the request is within its deadline, then succeeds', async () => {
    const expiresAt = new Date(Date.now() + 10 * 60_000).toISOString()
    checkPaymentStatus.mockResolvedValue({ ...base, gatewayFlow: 'push_request', expiresAt })
    renderPage('flow=push_request')
    await poll()
    for (let i = 0; i < 25; i++) {
      await act(async () => {
        jest.advanceTimersByTime(3000)
      })
    }
    expect(checkPaymentStatus.mock.calls.length).toBeGreaterThan(20)
    expect(screen.getByRole('heading', { name: es.paymentResult.pushTitle })).toBeTruthy()

    checkPaymentStatus.mockResolvedValue({ ...base, paid: true, status: 'completed', lastPaymentStatus: 'completed' })
    await act(async () => {
      jest.advanceTimersByTime(10_000) // backed-off cadence after the fast phase
    })
    expect(screen.getByRole('heading', { name: es.paymentResult.success })).toBeTruthy()
  })

  it('stops after the deadline (+grace) and shows the neutral "being verified" state (webhook-settled batch)', async () => {
    // Batch payments are settled by the provider webhook only: the status may
    // stay "pending" past expires_at — the screen must not loop forever.
    const expiresAt = new Date(Date.now() + 60_000).toISOString()
    checkPaymentStatus.mockResolvedValue({ ...base, gatewayFlow: 'push_request', expiresAt })
    renderPage('flow=push_request')
    await poll()
    for (let i = 0; i < 40; i++) {
      await act(async () => {
        jest.advanceTimersByTime(3000)
      })
    }
    expect(screen.getByRole('heading', { name: es.paymentResult.pending })).toBeTruthy()
    expect(screen.getByRole('button', { name: es.paymentResult.retry })).toBeTruthy()
    const calls = checkPaymentStatus.mock.calls.length
    await act(async () => {
      jest.advanceTimersByTime(5 * 60_000)
    })
    expect(checkPaymentStatus.mock.calls.length).toBe(calls) // polling stopped
  })

  it('gives up at the absolute ceiling even if the server deadline is far away', async () => {
    const expiresAt = new Date(Date.now() + 24 * 3600_000).toISOString()
    checkPaymentStatus.mockResolvedValue({ ...base, gatewayFlow: 'payer_initiated', expiresAt })
    renderPage('flow=payer_initiated')
    await poll()
    await act(async () => {
      for (let i = 0; i < 200; i++) jest.advanceTimersByTime(10_000)
    })
    for (let i = 0; i < 5; i++) {
      await act(async () => {
        jest.advanceTimersByTime(10_000)
      })
    }
    expect(screen.getByRole('heading', { name: es.paymentResult.pending })).toBeTruthy()
    // fast phase (20 × 3 s) then 10 s back-off, bounded by the 30 min ceiling
    expect(checkPaymentStatus.mock.calls.length).toBeLessThan(200)
  })
})
