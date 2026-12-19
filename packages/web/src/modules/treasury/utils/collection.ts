/**
 * Pure helpers of the collection / providers / review screens (F1, F2, F6).
 */

import type {
  CollectionChannel,
  CollectionMode,
  CollectionOverview,
  EntityBankAccount,
  GatewayReviewItem,
  PaymentProviderStatus,
  ReviewResolution,
} from '../types/collection';

export const COLLECTION_CHANNELS: readonly CollectionChannel[] = ['counter', 'bank_transfer', 'electronic'];
export const REVIEW_MIN_NOTE = 10;

/** Business codes the collection API answers (detail string). */
export const COLLECTION_ERROR_CODES = [
  'ENTITY_NOT_FOUND',
  'ACCOUNT_ALREADY_EXISTS',
  'LAST_ACCOUNT_OF_SELF_COLLECTING_ENTITY',
  'MOCK_FORBIDDEN_IN_PRODUCTION',
  'ENTITY_HAS_NO_COLLECTION_ACCOUNT',
  'COLLECTOR_ALWAYS_COLLECTS',
  'INVALID_BANK',
  'INVALID_ACCOUNT_NUMBER',
  'PURPOSE_REQUIRED',
  'PRIMARY_NEEDS_ACTIVE_PURPOSE',
  'FIELD_NOT_EDITABLE',
] as const;

/** Codes of the review / manual matching endpoints (F1). */
export const REVIEW_ERROR_CODES = [
  'INVALID_RESOLUTION',
  'JUSTIFICATION_REQUIRED',
  'PAYMENT_REQUIRED',
  'REVIEW_ALREADY_RESOLVED',
  'APPLY_ONLY_FOR_LATE_PAYMENT',
  'PAYMENT_NOT_REOPENABLE',
  'AMOUNT_OR_CURRENCY_MISMATCH',
  'LEGACY_PAYMENT_NOT_REAPPLICABLE',
  'OBLIGATIONS_PAID_OR_TAKEN_SINCE',
  'INSTALMENT_PAID_OR_TAKEN_SINCE',
  'REQUEST_PAID_OR_CLOSED_SINCE',
  'PAYMENT_BUSY',
  'PAYMENT_NOT_FOUND',
  // manual matching of a bank credit (POST /webhooks/transactions/reconcile)
  'NO_BANK_TRANSACTION',
  'BANK_TRANSACTION_NOT_FOUND',
  'BANK_TRANSACTION_ALREADY_RECONCILED',
  'PAYMENT_NOT_COMPLETED',
  'PAYMENT_ALREADY_LINKED',
  'CURRENCY_MISMATCH',
  'AMOUNT_MISMATCH',
] as const;

const KNOWN_CODES = new Set<string>([...COLLECTION_ERROR_CODES, ...REVIEW_ERROR_CODES]);

/** Stable code carried by an API error message, or null. */
export function knownErrorCode(message: string | undefined | null): string | null {
  const code = (message || '').trim();
  return KNOWN_CODES.has(code) ? code : null;
}

/** Mode of an entity channel: no routing row = treasury_collects. */
export function routingMode(
  overview: Pick<CollectionOverview, 'routing'>,
  entityCode: string,
  channel: CollectionChannel,
): CollectionMode {
  return overview.routing.find((r) => r.entity_code === entityCode && r.channel === channel)?.mode ?? 'treasury_collects';
}

/** Entities the Treasury must chase for a real account (alert banner). */
export function entitiesWithoutRealAccount(overview: Pick<CollectionOverview, 'coverage'>): string[] {
  return overview.coverage.filter((c) => !c.is_collector && c.missing_real_account).map((c) => c.entity_name);
}

/** Can this entity switch a channel to entity_collects? (UI mirror of the API rule) */
export function canEntityCollect(
  overview: Pick<CollectionOverview, 'accounts' | 'environment_is_production' | 'default_collector'>,
  entityCode: string,
): boolean {
  if (entityCode === overview.default_collector) return false;
  return overview.accounts.some(
    (a) =>
      a.entity_code === entityCode &&
      a.is_active &&
      a.accepts_collection &&
      (!a.is_mock || !overview.environment_is_production),
  );
}

export function accountsByEntity(accounts: EntityBankAccount[]): Array<[string, EntityBankAccount[]]> {
  const map = new Map<string, EntityBankAccount[]>();
  for (const a of accounts) {
    const list = map.get(a.entity_code) ?? [];
    list.push(a);
    map.set(a.entity_code, list);
  }
  return Array.from(map.entries());
}

export const isMockNumber = (value: string) => value.trim().toUpperCase().startsWith('MOCK-');

/** Decisions offered for a review item (the API enforces the same rules). */
export function allowedResolutions(item: Pick<GatewayReviewItem, 'review_reason' | 'resolved_at'>): ReviewResolution[] {
  if (item.resolved_at) return [];
  if (item.review_reason === 'late_payment') return ['apply', 'refund_required', 'link'];
  return ['refund_required', 'link'];
}

/** Received vs expected, in XAF units (null when unknown). */
export function amountGap(item: Pick<GatewayReviewItem, 'amount' | 'expected_amount'>): number | null {
  if (item.amount == null || item.expected_amount == null) return null;
  return item.amount - item.expected_amount;
}

export type ProviderHealth = 'ready' | 'disabled' | 'incomplete' | 'invalid';

export function providerHealth(p: PaymentProviderStatus): ProviderHealth {
  if (!p.profile_valid) return 'invalid';
  if (p.ready) return 'ready';
  if (!p.enabled_here) return 'disabled';
  return 'incomplete';
}

/** Secret roles still missing (names of roles, never values). */
export function missingSecrets(p: Pick<PaymentProviderStatus, 'secrets'>): string[] {
  return Object.entries(p.secrets)
    .filter(([, present]) => !present)
    .map(([role]) => role);
}
