/**
 * Collection / providers / review helpers (phases F1, F2, F6).
 */
import { describe, it, expect } from '@jest/globals';
import {
  COLLECTION_ERROR_CODES,
  REVIEW_ERROR_CODES,
  accountsByEntity,
  allowedResolutions,
  amountGap,
  applyRouteChange,
  canEntityCollect,
  groupRoutesByMethod,
  parseRoutePriority,
  entitiesWithoutRealAccount,
  isMockNumber,
  knownErrorCode,
  missingSecrets,
  providerHealth,
  routingMode,
} from '../utils/collection';
import type { CollectionOverview, EntityBankAccount, PaymentMethodRoute, PaymentProviderStatus } from '../types/collection';
import es from '../../../../messages/es.json';
import fr from '../../../../messages/fr.json';
import en from '../../../../messages/en.json';

const account = (over: Partial<EntityBankAccount> = {}): EntityBankAccount => ({
  id: 'a1',
  entity_code: 'AYUNTAMIENTO',
  bank_code: 'BANGE',
  label: 'x',
  account_number_masked: 'MOCK-AYU-BANGE-0001',
  iban_masked: null,
  currency: 'XAF',
  accepts_collection: true,
  accepts_reversement: true,
  is_primary_collection: true,
  is_primary_reversement: true,
  is_mock: true,
  is_active: true,
  notes: null,
  created_at: null,
  updated_at: null,
  ...over,
});

const overview = (over: Partial<CollectionOverview> = {}): CollectionOverview => ({
  environment_is_production: false,
  default_collector: 'TESORO',
  accounts: [account()],
  routing: [],
  coverage: [
    {
      entity_code: 'TESORO', entity_name: 'Tesoro', is_collector: true, active_accounts: 5, real_accounts: 5,
      has_collection_account: true, has_reversement_account: false, only_mock: false, missing_real_account: false,
    },
    {
      entity_code: 'AYUNTAMIENTO', entity_name: 'Ayuntamiento', is_collector: false, active_accounts: 5, real_accounts: 0,
      has_collection_account: true, has_reversement_account: true, only_mock: true, missing_real_account: true,
    },
  ],
  channels: ['counter', 'bank_transfer', 'electronic'],
  banks: ['BANGE'],
  ...over,
});

describe('routing', () => {
  it('no row means the Treasury collects', () => {
    expect(routingMode(overview(), 'AYUNTAMIENTO', 'counter')).toBe('treasury_collects');
  });

  it('reads an entity_collects row for its channel only', () => {
    const o = overview({
      routing: [{ entity_code: 'AYUNTAMIENTO', channel: 'counter', mode: 'entity_collects', updated_at: '', updated_by_name: null }],
    });
    expect(routingMode(o, 'AYUNTAMIENTO', 'counter')).toBe('entity_collects');
    expect(routingMode(o, 'AYUNTAMIENTO', 'electronic')).toBe('treasury_collects');
  });

  it('a mock account allows entity collection outside production only', () => {
    expect(canEntityCollect(overview(), 'AYUNTAMIENTO')).toBe(true);
    expect(canEntityCollect(overview({ environment_is_production: true }), 'AYUNTAMIENTO')).toBe(false);
    expect(canEntityCollect(overview({ environment_is_production: true, accounts: [account({ is_mock: false })] }), 'AYUNTAMIENTO')).toBe(true);
  });

  it('needs an active collection account and never applies to the collector', () => {
    expect(canEntityCollect(overview({ accounts: [account({ is_active: false })] }), 'AYUNTAMIENTO')).toBe(false);
    expect(canEntityCollect(overview({ accounts: [account({ accepts_collection: false })] }), 'AYUNTAMIENTO')).toBe(false);
    expect(canEntityCollect(overview({ accounts: [account({ entity_code: 'TESORO', is_mock: false })] }), 'TESORO')).toBe(false);
  });

  it('lists entities without a real account (collector excluded)', () => {
    expect(entitiesWithoutRealAccount(overview())).toEqual(['Ayuntamiento']);
  });
});

describe('accounts', () => {
  it('groups by entity keeping order', () => {
    const groups = accountsByEntity([account(), account({ id: 'b', entity_code: 'TESORO' }), account({ id: 'c' })]);
    expect(groups.map(([code, list]) => [code, list.length])).toEqual([['AYUNTAMIENTO', 2], ['TESORO', 1]]);
  });

  it('detects placeholder numbers', () => {
    expect(isMockNumber(' mock-x-1')).toBe(true);
    expect(isMockNumber('0123456789')).toBe(false);
  });
});

describe('review', () => {
  it('apply is offered only for late payments, nothing once resolved', () => {
    expect(allowedResolutions({ review_reason: 'late_payment', resolved_at: null, payment_id: 'p1' })).toEqual(['apply', 'refund_required', 'link']);
    expect(allowedResolutions({ review_reason: 'amount_mismatch', resolved_at: null, payment_id: 'p1' })).toEqual(['refund_required', 'link']);
    expect(allowedResolutions({ review_reason: 'late_payment', resolved_at: '2026-12-19', payment_id: 'p1' })).toEqual([]);
    // Batch late payment / double payment: no single payment to re-open.
    expect(allowedResolutions({ review_reason: 'late_payment', resolved_at: null, payment_id: null })).toEqual(['refund_required', 'link']);
    expect(allowedResolutions({ review_reason: 'duplicate_payment', resolved_at: null, payment_id: null })).toEqual(['refund_required', 'link']);
  });

  it('computes the gap only when both amounts are known', () => {
    expect(amountGap({ amount: 14000, expected_amount: 15000 })).toBe(-1000);
    expect(amountGap({ amount: null, expected_amount: 15000 })).toBeNull();
  });

  it('recognises business codes only', () => {
    expect(knownErrorCode('AMOUNT_MISMATCH')).toBe('AMOUNT_MISMATCH');
    expect(knownErrorCode('Request failed with status code 500')).toBeNull();
    expect(knownErrorCode(undefined)).toBeNull();
  });
});

describe('providers', () => {
  const provider = (over: Partial<PaymentProviderStatus> = {}): PaymentProviderStatus => ({
    code: 'ECOBANK_MPGS', name: 'x', profile_valid: true, profile_error: null, integration: 'legacy_gateway',
    spec_status: 'documented', spec_note: null, environment: 'staging', enabled_environments: [], enabled_here: false,
    secrets: { webhook: false, api_password: true }, gateway_registered: false, webhook_configured: false,
    capabilities: {}, ready: false, updated_at: null, ...over,
  });

  it('health states', () => {
    expect(providerHealth(provider())).toBe('disabled');
    expect(providerHealth(provider({ enabled_here: true }))).toBe('incomplete');
    expect(providerHealth(provider({ ready: true, enabled_here: true }))).toBe('ready');
    expect(providerHealth(provider({ profile_valid: false }))).toBe('invalid');
  });

  it('lists missing secret roles, never values', () => {
    expect(missingSecrets(provider())).toEqual(['webhook']);
  });
});

describe('i18n', () => {
  const catalogs = { es, fr, en } as unknown as Record<string, { treasuryCollection: { errors: { codes: Record<string, string> } } }>;
  it.each(Object.keys(catalogs))('%s translates every business code', (lang) => {
    const codes = catalogs[lang].treasuryCollection.errors.codes;
    for (const code of [...COLLECTION_ERROR_CODES, ...REVIEW_ERROR_CODES]) {
      expect(typeof codes[code]).toBe('string');
    }
  });
});

describe('method routing (F6b)', () => {
  const route = (over: Partial<PaymentMethodRoute>): PaymentMethodRoute => ({
    payment_method: 'mobile_money', provider_code: 'MUNI_DINERO', provider_name: 'Muni Dinero',
    priority: 10, is_active: true, flow: 'push_request', ready: true, ...over,
  });

  it('groups every electronic method by priority and flags the ones not offered', () => {
    const groups = groupRoutesByMethod([
      route({ provider_code: 'GETESA_MONEY', priority: 20, ready: false }),
      route({}),
      route({ payment_method: 'card', provider_code: 'BANGE', flow: 'redirect', ready: false }),
    ]);
    expect(groups.map((g) => g.method)).toEqual(['mobile_money', 'card', 'bank_transfer']);
    expect(groups[0].routes.map((r) => r.provider_code)).toEqual(['MUNI_DINERO', 'GETESA_MONEY']);
    expect(groups.map((g) => g.offered)).toEqual([true, false, false]);
    expect(groups[2].routes).toEqual([]);
  });

  it('accepts priorities 1..999 only', () => {
    expect(parseRoutePriority('1')).toBe(1);
    expect(parseRoutePriority(' 999 ')).toBe(999);
    for (const bad of ['0', '1000', '-1', '1.5', '', 'abc']) expect(parseRoutePriority(bad)).toBeNull();
  });

  it('applies a change optimistically (a deactivated route is never ready)', () => {
    const list = [route({}), route({ provider_code: 'GETESA_MONEY' })];
    const next = applyRouteChange(list, { payment_method: 'mobile_money', provider_code: 'MUNI_DINERO', priority: 5, is_active: false });
    expect(next[0]).toMatchObject({ priority: 5, is_active: false, ready: false });
    expect(next[1]).toEqual(list[1]);
  });

  it('has the routing labels in the 3 languages', () => {
    type Routes = { methods: Record<string, string>; flows: Record<string, string> };
    const catalogs = { es, fr, en } as unknown as Record<string, { treasuryCollection: { methodRoutes: Routes } }>;
    for (const lang of ['es', 'fr', 'en'] as const) {
      const m = catalogs[lang].treasuryCollection.methodRoutes;
      for (const k of ['mobile_money', 'card', 'bank_transfer'] as const) expect(m.methods[k]).toBeTruthy();
      for (const k of ['redirect', 'push_request', 'payer_initiated', 'unknown'] as const) expect(m.flows[k]).toBeTruthy();
    }
  });
});
