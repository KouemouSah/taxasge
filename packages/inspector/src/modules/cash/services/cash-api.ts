/**
 * Field cash API (phase E) — backend app/modules/payments/api/cash_routes.py.
 * The inspector's drawer is the "field" kind; checks are refused in the field.
 */

import { apiGet, apiPost } from '@core/api/client';
import { API_ENDPOINTS } from '@core/api/endpoints';
import { IDEMPOTENCY_HEADER } from '@core/api/idempotency';
import type { Billetage } from './cash-utils';

export type CashSessionStatus = 'open' | 'closed' | 'remitted' | 'counted' | 'booked' | 'discrepancy' | 'cancelled';

export interface CashBlockStatus {
  blocked: boolean;
  reason: 'CASH_BLOCKED_UNREMITTED' | 'CASH_BLOCKED_CEILING' | null;
  overdue_since: string | null;
  held: number;
  max_held: number | null;
  max_hours: number;
  lifted_until: string | null;
}

export interface CashSession {
  id: string;
  session_number: string;
  kind: 'counter' | 'field';
  status: CashSessionStatus;
  business_date: string;
  opened_at: string;
  closed_at: string | null;
  opening_float: number;
  expected_cash: number;
  payments_count: number;
  declared_cash: number | null;
  variance: number | null;
  agent_id: string;
}

export interface CashCurrent {
  sessions: CashSession[];
  blocks: { counter: CashBlockStatus; field: CashBlockStatus };
  open: { counter: CashSession | null; field: CashSession | null };
  denominations: unknown;
}

export interface CashCount {
  count_no: number;
  role: 'declared' | 'counted';
  cash_total: number;
  variance: number | null;
  justification: string | null;
  counted_by_name: string | null;
}

export interface CashSessionDetail extends CashSession {
  agent_name: string | null;
  site_name: string | null;
  entity_code: string;
  expected_cash_total: number;
  counts: CashCount[];
}

export interface CashQueueItem {
  id: string;
  session_number: string;
  kind: 'counter' | 'field';
  status: CashSessionStatus;
  agent_name: string | null;
  site_name: string | null;
  expected_total: number;
  remitted_at: string | null;
}

export interface CashCountResult {
  booked: boolean;
  variance?: number | null;
}

const billetagePayload = (b: Billetage): Billetage => ({ notes: { ...b.notes }, coins: { ...b.coins } });

export const cashApi = {
  current: () => apiGet<CashCurrent>(API_ENDPOINTS.cash.current),
  close: () => apiPost<{ session: CashSession }>(API_ENDPOINTS.cash.close, { kind: 'field' }),
  remit: (sessionId: string, billetage: Billetage, key: string) =>
    apiPost<{ session: CashSession; replayed: boolean }>(
      API_ENDPOINTS.cash.remit(sessionId),
      { billetage: billetagePayload(billetage), check_count: 0, check_total: 0 },
      { headers: { [IDEMPOTENCY_HEADER]: key } },
    ),
  remitQr: (sessionId: string) =>
    apiGet<{ session_number: string; payload: string; qr_png_base64: string }>(API_ENDPOINTS.cash.remitQr(sessionId)),
  queue: () =>
    apiGet<{ items: CashQueueItem[]; next_cursor: string | null }>(API_ENDPOINTS.cash.remittances, {
      kind: 'field',
      limit: 50,
    }),
  lookup: (payload: string) => apiPost<CashSessionDetail>(API_ENDPOINTS.cash.lookup, { payload }),
  session: (sessionId: string) => apiGet<CashSessionDetail>(API_ENDPOINTS.cash.session(sessionId)),
  count: (sessionId: string, billetage: Billetage, justification: string, key: string) =>
    apiPost<CashCountResult>(
      API_ENDPOINTS.cash.count(sessionId),
      { billetage: billetagePayload(billetage), check_count: 0, check_total: 0, justification: justification || null },
      { headers: { [IDEMPOTENCY_HEADER]: key } },
    ),
  resolve: (sessionId: string, justification: string) =>
    apiPost<CashCountResult>(API_ENDPOINTS.cash.resolve(sessionId), { justification }),
};
