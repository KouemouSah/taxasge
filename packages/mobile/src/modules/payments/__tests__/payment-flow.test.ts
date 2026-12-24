/**
 * F6b — pure logic of the mobile money routing journey: GQ phone rule,
 * wallet choice, routing after initiation, waiting-screen countdown/state.
 */
import { isValidGqPhone, maskGqPhone, normalizeGqPhone } from '../utils/gq-phone';
import {
  EXPIRY_GRACE_SECONDS,
  MAX_AWAITING_POLL_SECONDS,
  awaitingMaxAttempts,
  awaitingPhase,
  awaitingRouteParams,
  formatCountdown,
  isAwaitingSettled,
  needsProviderChoice,
  needsQuoteRefresh,
  nextStepAfterInitiation,
  parseAwaitingFlow,
  parseIsoParam,
  parsePhoneMask,
  paymentResultHref,
  paymentRoutingErrorCode,
  phoneRequiredFor,
  providerChoiceComplete,
  providerCodeToSend,
  secondsLeft,
  wizardConflictKey,
  wizardPaymentConflictCode,
} from '../utils/payment-flow';
import type { RoutedPaymentMethod } from '../types/payments.types';

const MUNI = { code: 'MUNI_DINERO', name: 'Muni Dinero', flow: 'push_request' as const, push_timeout_seconds: 180 };
const GETESA = { code: 'GETESA_MONEY', name: 'GETESA Money', flow: 'payer_initiated' as const, push_timeout_seconds: null };
const BANGE = { code: 'BANGE', name: 'BANGE', flow: 'redirect' as const, push_timeout_seconds: null };

describe('GQ phone (mirror of backend app/core/phone.py)', () => {
  it.each([
    ['222123456', '+240222123456'],
    ['+240 222 123 456', '+240222123456'],
    ['00240-555-123-456', '+240555123456'],
    ['240551123456', '+240551123456'],
    ['(333) 123.456', '+240333123456'],
    ['+222123456', '+240222123456'],
  ])('accepts %s', (raw, e164) => {
    expect(normalizeGqPhone(raw)).toBe(e164);
    expect(isValidGqPhone(raw)).toBe(true);
  });

  it.each([
    '123456789', // unknown operator prefix
    '2221234', // too short
    '+33 6 12 34 56 78', // foreign
    '222-12a-456',
    '',
    '241222123456', // wrong country code
  ])('rejects %s', (raw) => {
    expect(normalizeGqPhone(raw)).toBeNull();
    expect(isValidGqPhone(raw)).toBe(false);
  });

  it('rejects null/undefined and masks like the backend', () => {
    expect(normalizeGqPhone(null)).toBeNull();
    expect(normalizeGqPhone(undefined)).toBeNull();
    expect(maskGqPhone('+240222123456')).toBe('+240*****3456');
    expect(maskGqPhone('')).toBe('-');
  });
});

describe('wallet choice and phone rule', () => {
  const twoWallets: RoutedPaymentMethod = { requires_phone: true, providers: [MUNI, GETESA], requires_provider_choice: true };
  const oneWallet: RoutedPaymentMethod = { requires_phone: true, providers: [MUNI], requires_provider_choice: false };
  const redirectOnly: RoutedPaymentMethod = { requires_phone: false, providers: [BANGE], requires_provider_choice: false };
  const cash: RoutedPaymentMethod = { requires_phone: false, providers: [] };

  it('asks for a wallet only when several are offered', () => {
    expect(needsProviderChoice(twoWallets)).toBe(true);
    expect(needsProviderChoice(oneWallet)).toBe(false);
    expect(needsProviderChoice(cash)).toBe(false);
    expect(needsProviderChoice(undefined)).toBe(false);
    expect(providerChoiceComplete(twoWallets, null)).toBe(false);
    expect(providerChoiceComplete(twoWallets, 'UNKNOWN')).toBe(false);
    expect(providerChoiceComplete(twoWallets, 'GETESA_MONEY')).toBe(true);
    expect(providerChoiceComplete(oneWallet, null)).toBe(true);
  });

  it('asks for the phone only when the serving wallet pushes an approval', () => {
    expect(phoneRequiredFor(twoWallets, null)).toBe(false);
    expect(phoneRequiredFor(twoWallets, 'MUNI_DINERO')).toBe(true);
    expect(phoneRequiredFor(twoWallets, 'GETESA_MONEY')).toBe(false);
    expect(phoneRequiredFor(oneWallet, null)).toBe(true);
    expect(phoneRequiredFor(redirectOnly, null)).toBe(false);
    expect(phoneRequiredFor(undefined, null)).toBe(false);
  });

  it('sends provider_code only when the payer had to choose', () => {
    expect(providerCodeToSend(twoWallets, 'MUNI_DINERO')).toBe('MUNI_DINERO');
    expect(providerCodeToSend(twoWallets, 'BANGE')).toBeUndefined();
    expect(providerCodeToSend(oneWallet, 'MUNI_DINERO')).toBeUndefined();
  });
});

describe('routing after initiation', () => {
  it('redirect keeps opening the checkout page', () => {
    expect(nextStepAfterInitiation({ success: true, action_type: 'redirect', redirect_url: 'https://pay/x' }))
      .toEqual({ kind: 'redirect', url: 'https://pay/x' });
  });

  it('wait_confirmation goes to the waiting screen without redirect', () => {
    const step = nextStepAfterInitiation({
      success: true,
      action_type: 'wait_confirmation',
      expires_at: '2026-12-21T10:03:00Z',
      instructions: { flow: 'push_request', payment_reference: 'REF1', payer_phone_masked: '+240*****3456', merchant_code: null, ussd_code: null },
    });
    expect(step).toMatchObject({ kind: 'await', flow: 'push_request', expiresAt: '2026-12-21T10:03:00Z' });
  });

  it('payer_instructions goes to the waiting screen with the merchant code', () => {
    const step = nextStepAfterInitiation({
      success: true,
      action_type: 'payer_instructions',
      instructions: { flow: 'payer_initiated', payment_reference: 'REF2', payer_phone_masked: null, merchant_code: '12345', ussd_code: '*222#' },
    });
    expect(step.kind).toBe('await');
    if (step.kind !== 'await') return;
    expect(step.flow).toBe('payer_initiated');
    const params = awaitingRouteParams('sr-1', step, { sessionId: 'ws-1', paymentId: 'p-1' });
    // Payer instructions are never put in the route (phishing via deep link):
    // the waiting screen reads them from the server-side status poll.
    expect(params).toEqual({
      service_request_id: 'sr-1', flow: 'payer_initiated', session_id: 'ws-1', payment_id: 'p-1',
    });
    const href = paymentResultHref(params);
    expect(href.startsWith('/wizard/payment-result?')).toBe(true);
    expect(href).not.toMatch(/merchant_code|ussd_code|reference|12345/);
  });

  it('never puts a raw phone in the route, only the backend mask', () => {
    const step = nextStepAfterInitiation({
      success: true, action_type: 'wait_confirmation',
      instructions: { flow: 'push_request', payment_reference: null, payer_phone_masked: '+240*****3456', merchant_code: null, ussd_code: null },
    });
    if (step.kind !== 'await') throw new Error('expected await');
    const href = paymentResultHref(awaitingRouteParams('sr-1', step));
    expect(href).not.toMatch(/222123456/);
    expect(decodeURIComponent(href)).toContain('phone_masked=+240*****3456');
  });

  it('cash / check and failures do nothing', () => {
    expect(nextStepAfterInitiation({ success: true, action_type: 'agent_validation_cash' })).toEqual({ kind: 'none' });
    expect(nextStepAfterInitiation({ success: false, action_type: 'wait_confirmation' })).toEqual({ kind: 'none' });
  });

  it('validates the display-only params (mask, date) and drops anything else', () => {
    expect(parsePhoneMask('+240*****3456')).toBe('+240*****3456');
    expect(parsePhoneMask('Call 0800 FAKE')).toBeNull();
    expect(parsePhoneMask('+240222123456')).toBeNull();
    expect(parsePhoneMask(undefined)).toBeNull();
    expect(parseIsoParam('2026-12-21T10:03:00Z')).toBe('2026-12-21T10:03:00Z');
    expect(parseIsoParam('soon')).toBeNull();
  });

  it('parses the flow param defensively', () => {
    expect(parseAwaitingFlow('push_request')).toBe('push_request');
    expect(parseAwaitingFlow('payer_initiated')).toBe('payer_initiated');
    expect(parseAwaitingFlow('redirect')).toBeNull();
    expect(parseAwaitingFlow(undefined)).toBeNull();
  });
});

describe('routing error codes', () => {
  it('reads the code from every entry point shape', () => {
    expect(paymentRoutingErrorCode({ success: false, error: 'PROVIDER_REQUIRED' })).toBe('PROVIDER_REQUIRED');
    expect(paymentRoutingErrorCode({ response: { data: { detail: { code: 'PHONE_INVALID', message_es: 'x' } } } }))
      .toBe('PHONE_INVALID');
    expect(paymentRoutingErrorCode({
      response: { data: { detail: { code: 'PAYMENT_FAILED', details: { payment_error: 'PROVIDER_NOT_AVAILABLE' } } } },
    })).toBe('PROVIDER_NOT_AVAILABLE');
    expect(paymentRoutingErrorCode({ response: { data: { detail: { code: 'PLAN_ALREADY_ACTIVE' } } } })).toBeNull();
    expect(paymentRoutingErrorCode(new Error('boom'))).toBeNull();
    expect(paymentRoutingErrorCode(null)).toBeNull();
  });
});

describe('wizard payment conflicts (server-side re-check)', () => {
  const http = (code: string) => ({ response: { status: 409, data: { detail: { code, message: 'x' } } } });

  it('asks for a fresh quote when the amount or the checks changed', () => {
    for (const code of ['TARIFF_CHANGED', 'NOT_READY_FOR_PAYMENT', 'VALIDATION_ERRORS'] as const) {
      expect(wizardPaymentConflictCode(http(code))).toBe(code);
      expect(needsQuoteRefresh(code)).toBe(true);
      expect(paymentRoutingErrorCode(http(code))).toBeNull();
    }
  });

  it('only explains a busy session', () => {
    for (const code of ['SESSION_LOCKED', 'PAYMENT_IN_PROGRESS'] as const) {
      expect(wizardPaymentConflictCode(http(code))).toBe(code);
      expect(needsQuoteRefresh(code)).toBe(false);
    }
    expect(wizardConflictKey('PAYMENT_IN_PROGRESS')).toBe('payments.wizardConflict.PAYMENT_IN_PROGRESS');
  });

  it('ignores unrelated failures', () => {
    expect(wizardPaymentConflictCode(http('PAYMENT_FAILED'))).toBeNull();
    expect(wizardPaymentConflictCode(http('PHONE_INVALID'))).toBeNull();
    expect(wizardPaymentConflictCode(new Error('boom'))).toBeNull();
    expect(wizardPaymentConflictCode(null)).toBeNull();
  });
});

describe('waiting screen countdown and state', () => {
  const NOW = Date.parse('2026-12-21T10:00:00Z');

  it('counts down to expires_at', () => {
    expect(secondsLeft('2026-12-21T10:03:00Z', NOW)).toBe(180);
    expect(secondsLeft('2026-12-21T09:59:00Z', NOW)).toBe(-60);
    expect(secondsLeft(null, NOW)).toBeNull();
    expect(secondsLeft('not-a-date', NOW)).toBeNull();
    expect(formatCountdown(180)).toBe('3:00');
    expect(formatCountdown(65)).toBe('1:05');
    expect(formatCountdown(-5)).toBe('0:00');
    expect(formatCountdown(3725)).toBe('1:02:05');
  });

  it('polls until the deadline plus grace, capped', () => {
    expect(awaitingMaxAttempts('2026-12-21T10:03:00Z', NOW, 3000))
      .toBe(Math.ceil(((180 + EXPIRY_GRACE_SECONDS) * 1000) / 3000));
    expect(awaitingMaxAttempts('2026-12-23T10:00:00Z', NOW, 3000))
      .toBe(Math.ceil((MAX_AWAITING_POLL_SECONDS * 1000) / 3000));
    expect(awaitingMaxAttempts(null, NOW, 3000)).toBe(100);
    expect(awaitingMaxAttempts('2026-12-21T09:00:00Z', NOW, 3000)).toBe(15);
  });

  it('waits while the latest payment is open', () => {
    const data = { status: 'processing', last_payment_status: 'pending' };
    expect(awaitingPhase(data, { pollingExhausted: false, secondsLeft: 120 })).toBe('waiting');
    expect(awaitingPhase(null, { pollingExhausted: false, secondsLeft: 120 })).toBe('loading');
    expect(isAwaitingSettled(data)).toBe(false);
  });

  it('stops on completed, failed, or cancelled (= expired, retry)', () => {
    expect(awaitingPhase({ status: 'processing', last_payment_status: 'completed' }, { pollingExhausted: false, secondsLeft: 10 }))
      .toBe('completed');
    expect(awaitingPhase({ status: 'completed', paid: true }, { pollingExhausted: false, secondsLeft: 10 })).toBe('completed');
    expect(awaitingPhase({ status: 'processing', last_payment_status: 'failed' }, { pollingExhausted: false, secondsLeft: 10 }))
      .toBe('failed');
    expect(awaitingPhase({ status: 'pending', last_payment_status: 'cancelled' }, { pollingExhausted: false, secondsLeft: -3 }))
      .toBe('expired');
    expect(isAwaitingSettled({ status: 'pending', last_payment_status: 'cancelled' })).toBe(true);
    expect(isAwaitingSettled({ status: 'completed', last_payment_status: null })).toBe(true);
  });

  it('a previous failed attempt does not hide the payment in progress', () => {
    const data = { status: 'failed', last_payment_status: 'processing' };
    expect(awaitingPhase(data, { pollingExhausted: false, secondsLeft: 60 })).toBe('waiting');
    expect(isAwaitingSettled(data)).toBe(false);
  });

  it('past the deadline without a server verdict: "still checking", never "expired"', () => {
    const data = { status: 'processing', last_payment_status: 'processing' };
    expect(awaitingPhase(data, { pollingExhausted: false, secondsLeft: -10 })).toBe('waiting');
    expect(awaitingPhase(data, { pollingExhausted: false, secondsLeft: -(EXPIRY_GRACE_SECONDS + 1) })).toBe('timeout');
    expect(awaitingPhase(data, { pollingExhausted: true, secondsLeft: null })).toBe('timeout');
  });
});
