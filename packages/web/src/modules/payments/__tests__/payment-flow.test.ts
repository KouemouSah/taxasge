/**
 * Phase F6b — wallet payment helpers: GQ phone rule (mirrors
 * backend app/core/phone.py), wallet/phone selection, waiting-screen URL
 * (security: no instruction value ever travels in / is read from the URL)
 * and the polling decision.
 */
import { describe, it, expect, beforeEach } from '@jest/globals'
import { isValidGqPhone, normalizeGqPhone } from '../utils/gq-phone'
import {
  buildWaitUrl,
  canSubmitElectronic,
  displayableInstructions,
  EXPIRY_GRACE_MS,
  MAX_WAIT_MS,
  POLL_FAST_MS,
  POLL_SLOW_MS,
  pollDelayMs,
  formatCountdown,
  parseWaitParams,
  phoneToSend,
  pollOutcome,
  providerCodeToSend,
  readMaskedPhone,
  safeBackPath,
  secondsLeft,
  walletWaitUrl,
  type ElectronicMethodInfo,
} from '../utils/payment-flow'
import {
  isPaymentBusyCode,
  isQuoteConflictCode,
  isRoutingErrorCode,
  isWalletActionType,
  transformInstructions,
} from '../types/routing'

const REQ = '0b5f1c3e-8a2d-4c1b-9e7f-abcdefabcdef'

describe('GQ phone rule', () => {
  it.each([
    ['222123456', '+240222123456'],
    ['333 123 456', '+240333123456'],
    ['551-12-34-56', '+240551123456'],
    ['+240 555 123 456', '+240555123456'],
    ['00240555123456', '+240555123456'],
    ['240222123456', '+240222123456'],
    ['(222) 123.456', '+240222123456'],
  ])('accepts %s', (raw, e164) => {
    expect(normalizeGqPhone(raw)).toBe(e164)
    expect(isValidGqPhone(raw)).toBe(true)
  })

  it.each(['', '22212345', '2221234567', '123456789', '+33612345678', '444123456', '+240 123 456 789', 'abc222123456', null, undefined])(
    'rejects %s',
    (raw) => {
      expect(normalizeGqPhone(raw as string | null | undefined)).toBeNull()
      expect(isValidGqPhone(raw as string | null | undefined)).toBe(false)
    },
  )
})

describe('wallet / phone selection', () => {
  const twoWallets: ElectronicMethodInfo = {
    requiresProviderChoice: true,
    requiresPhone: true,
    providers: [
      { code: 'MUNI_DINERO', name: 'Muni Dinero', flow: 'push_request', pushTimeoutSeconds: 120 },
      { code: 'GETESA_MONEY', name: 'GETESA Money', flow: 'payer_initiated', pushTimeoutSeconds: null },
    ],
  }
  const oneRedirect: ElectronicMethodInfo = {
    requiresProviderChoice: false,
    requiresPhone: false,
    providers: [{ code: 'BANGE', name: 'BANGE', flow: 'redirect', pushTimeoutSeconds: null }],
  }

  it('sends provider_code only when the payer had to choose, and only a listed one', () => {
    expect(providerCodeToSend(twoWallets, 'MUNI_DINERO')).toBe('MUNI_DINERO')
    expect(providerCodeToSend(twoWallets, 'OTHER')).toBeUndefined()
    expect(providerCodeToSend(oneRedirect, 'BANGE')).toBeUndefined()
    expect(providerCodeToSend(null, 'BANGE')).toBeUndefined()
  })

  it('sends the phone only when a provider pushes an approval request', () => {
    expect(phoneToSend(twoWallets, ' 222123456 ')).toBe('222123456')
    expect(phoneToSend(oneRedirect, '222123456')).toBeUndefined()
  })

  it('blocks submit until the wallet and a valid phone are given', () => {
    expect(canSubmitElectronic(twoWallets, null, '222123456')).toBe(false)
    expect(canSubmitElectronic(twoWallets, 'MUNI_DINERO', '123')).toBe(false)
    expect(canSubmitElectronic(twoWallets, 'MUNI_DINERO', '+240 222 123 456')).toBe(true)
    expect(canSubmitElectronic(oneRedirect, null, '')).toBe(true)
    expect(canSubmitElectronic({ requiresPhone: false }, null, '')).toBe(true) // cash
    expect(canSubmitElectronic(null, null, '')).toBe(false)
  })

  it('recognises wallet actions and routing error codes', () => {
    expect(isWalletActionType('wait_confirmation')).toBe(true)
    expect(isWalletActionType('payer_instructions')).toBe(true)
    expect(isWalletActionType('redirect')).toBe(false)
    expect(isWalletActionType(null)).toBe(false)
    expect(isRoutingErrorCode('PROVIDER_REQUIRED')).toBe(true)
    expect(isRoutingErrorCode('PAYMENT_FAILED')).toBe(false)
  })

  it('separates quote conflicts (refresh the amount) from busy sessions', () => {
    for (const code of ['TARIFF_CHANGED', 'NOT_READY_FOR_PAYMENT', 'VALIDATION_ERRORS']) {
      expect(isQuoteConflictCode(code)).toBe(true)
      expect(isPaymentBusyCode(code)).toBe(false)
      expect(isRoutingErrorCode(code)).toBe(false)
    }
    for (const code of ['SESSION_LOCKED', 'PAYMENT_IN_PROGRESS']) {
      expect(isPaymentBusyCode(code)).toBe(true)
      expect(isQuoteConflictCode(code)).toBe(false)
    }
    expect(isQuoteConflictCode('PAYMENT_FAILED')).toBe(false)
    expect(isQuoteConflictCode(null)).toBe(false)
    expect(isPaymentBusyCode(undefined)).toBe(false)
  })

  it('maps backend instructions to camelCase', () => {
    expect(transformInstructions({ flow: 'payer_initiated', merchant_code: 'M1', payment_reference: 'R1' })).toEqual({
      flow: 'payer_initiated', paymentReference: 'R1', payerPhoneMasked: null, merchantCode: 'M1', ussdCode: null,
    })
    expect(transformInstructions(null)).toBeNull()
  })
})

describe('waiting-screen URL (security)', () => {
  beforeEach(() => window.sessionStorage.clear())

  const payerInitiation = {
    actionType: 'payer_instructions',
    instructions: {
      flow: 'payer_initiated' as const,
      paymentReference: 'REF-1',
      payerPhoneMasked: null,
      merchantCode: '123456',
      ussdCode: '*222#',
    },
  }

  it('never puts an instruction value in the URL', () => {
    const url = buildWaitUrl({ locale: 'fr', requestId: REQ, initiation: payerInitiation, backPath: `/fr/dashboard/empresas/${REQ}` })
    expect(url).toBe(
      `/fr/dashboard/service-requests/${REQ}/payment/result?flow=payer_initiated&back=%2Ffr%2Fdashboard%2Fempresas%2F${REQ}`,
    )
    expect(url).not.toMatch(/merchant|ussd|ref=|123456|REF-1|expires/)
  })

  it('ignores merchant / ussd / ref (and any instruction) given in the URL', () => {
    const params = new URLSearchParams(
      'flow=payer_initiated&merchant=ATTACKER&ussd=*999%23&ref=EVIL&expires=2099-01-01T00:00:00Z&back=/es/dashboard/empresas/x',
    )
    const wait = parseWaitParams(params)
    expect(wait).toEqual({ flow: 'payer_initiated', backPath: '/es/dashboard/empresas/x' })
    expect(JSON.stringify(wait)).not.toMatch(/ATTACKER|EVIL|999|2099/)
  })

  it('returns null for a non-wallet action, a non-UUID request or a bank return', () => {
    expect(buildWaitUrl({ locale: 'es', requestId: REQ, initiation: { actionType: 'redirect' } })).toBeNull()
    expect(buildWaitUrl({ locale: 'es', requestId: '../x', initiation: payerInitiation })).toBeNull()
    expect(parseWaitParams(new URLSearchParams('status=failed'))).toBeNull()
    expect(parseWaitParams(new URLSearchParams('flow=redirect'))).toBeNull()
  })

  it('only allows internal "Try again" paths', () => {
    expect(safeBackPath('/es/dashboard/service-requests/abc/wizard')).toBe('/es/dashboard/service-requests/abc/wizard')
    expect(safeBackPath('/es/dashboard/batch-requests/abc')).toBe('/es/dashboard/batch-requests/abc')
    expect(safeBackPath('https://evil.example/es/dashboard/empresas/x')).toBeNull()
    expect(safeBackPath('//evil.example')).toBeNull()
    expect(safeBackPath('/es/dashboard/empresas/x/../../admin')).toBeNull()
    expect(safeBackPath('/de/dashboard/empresas/x')).toBeNull()
  })

  it('hands the masked phone over through sessionStorage, never the URL', () => {
    const url = walletWaitUrl({
      locale: 'es',
      requestId: REQ,
      initiation: {
        actionType: 'wait_confirmation',
        instructions: { flow: 'push_request', paymentReference: null, payerPhoneMasked: '+240*****3456', merchantCode: null, ussdCode: null },
      },
    })
    expect(url).not.toMatch(/3456|240/)
    expect(readMaskedPhone(REQ)).toBe('+240*****3456')
  })

  it('refuses anything but a masked phone in storage', () => {
    window.sessionStorage.setItem(`payment-wait:${REQ}`, '+240222123456')
    expect(readMaskedPhone(REQ)).toBeNull()
  })

  it('displays instructions only when the server sent payer-initiated codes', () => {
    expect(displayableInstructions(payerInitiation.instructions)).toEqual(payerInitiation.instructions)
    expect(displayableInstructions(null)).toBeNull()
    expect(displayableInstructions({ ...payerInitiation.instructions, flow: 'push_request' })).toBeNull()
    expect(
      displayableInstructions({ flow: 'payer_initiated', paymentReference: null, payerPhoneMasked: null, merchantCode: null, ussdCode: null }),
    ).toBeNull()
  })
})

describe('polling decision', () => {
  const now = Date.parse('2026-12-21T10:00:00Z')
  const ctx = { attempt: 1, maxAttempts: 20, now, expiresAt: null }

  it('stops on completed, failed and cancelled (expired request)', () => {
    expect(pollOutcome({ paid: true, status: 'pending' }, ctx)).toBe('success')
    expect(pollOutcome({ paid: false, status: 'pending', lastPaymentStatus: 'completed' }, ctx)).toBe('success')
    expect(pollOutcome({ paid: false, status: 'failed' }, ctx)).toBe('failed')
    expect(pollOutcome({ paid: false, status: 'pending', lastPaymentStatus: 'failed' }, ctx)).toBe('failed')
    expect(pollOutcome({ paid: false, status: 'pending', lastPaymentStatus: 'cancelled' }, ctx)).toBe('expired')
  })

  it('keeps polling past 60 s while the phone request is within its deadline (+grace)', () => {
    const expiresAt = new Date(now + 60_000).toISOString()
    const late = { ...ctx, attempt: 40 }
    expect(pollOutcome({ paid: false, status: 'pending', lastPaymentStatus: 'pending', expiresAt }, late)).toBe('continue')
    expect(
      pollOutcome({ paid: false, status: 'pending', expiresAt }, { ...late, now: now + 60_000 + EXPIRY_GRACE_MS - 1 }),
    ).toBe('continue')
    expect(
      pollOutcome({ paid: false, status: 'pending', expiresAt }, { ...late, now: now + 60_000 + EXPIRY_GRACE_MS + 1 }),
    ).toBe('timeout')
  })

  it('gives up after the attempt budget without a deadline', () => {
    expect(pollOutcome({ paid: false, status: 'pending' }, { ...ctx, attempt: 19 })).toBe('continue')
    expect(pollOutcome({ paid: false, status: 'pending' }, { ...ctx, attempt: 20 })).toBe('timeout')
  })

  it('times out at the absolute ceiling whatever the server deadline, terminal states first', () => {
    const now = Date.now()
    const expiresAt = new Date(now + 24 * 3600_000).toISOString()
    const c = { attempt: 300, maxAttempts: 20, now, expiresAt: null, startedAt: now - MAX_WAIT_MS }
    expect(pollOutcome({ paid: false, status: 'pending', expiresAt }, c)).toBe('timeout')
    expect(pollOutcome({ paid: false, status: 'pending', expiresAt }, { ...c, startedAt: now - MAX_WAIT_MS + 1 })).toBe('continue')
    expect(pollOutcome({ paid: true, status: 'completed', expiresAt }, c)).toBe('success')
  })

  it('backs off after the fast polling phase', () => {
    expect(pollDelayMs(1)).toBe(POLL_FAST_MS)
    expect(pollDelayMs(19)).toBe(POLL_FAST_MS)
    expect(pollDelayMs(20)).toBe(POLL_SLOW_MS)
  })

  it('formats the countdown', () => {
    expect(secondsLeft(new Date(now + 90_500).toISOString(), now)).toBe(91)
    expect(secondsLeft(new Date(now - 1000).toISOString(), now)).toBe(0)
    expect(secondsLeft(null, now)).toBeNull()
    expect(formatCountdown(91)).toBe('1:31')
    expect(formatCountdown(5)).toBe('0:05')
  })
})
