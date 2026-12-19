/**
 * Cash module API (phase E).
 *
 * BACKEND: /api/v1/treasury/cash/* (payments/api/cash_routes.py)
 *  - agent: sessions/current|open|close, sessions/{id}/remit|remit-qr
 *  - supervisor: remittances (queue), remittances/lookup, sessions/{id}/count|resolve,
 *    blocks/{agent}/lift
 *  - both (scope checked server side): sessions/{id}, sessions/{id}/arqueo.pdf
 *  - reports: stats (phase E5)
 */

import apiClient from '@/core/api/client';
import type {
  CashCountResult,
  CashCurrent,
  CashKind,
  CashQueuePage,
  CashQueueParams,
  CashRemitQr,
  CashSession,
  CashSessionDetail,
  CashStats,
  CashStatsParams,
  CashTenderInput,
} from '../types/cash';
import { billetagePayload } from '../utils/cash';

const BASE = '/treasury/cash';

const idem = (key?: string) => (key ? { headers: { 'Idempotency-Key': key } } : undefined);

const tender = (input: CashTenderInput) => ({
  billetage: billetagePayload(input.billetage),
  check_count: input.check_count,
  check_total: input.check_total,
});

export const cashApi = {
  getCurrent: async (): Promise<CashCurrent> =>
    (await apiClient.get<CashCurrent>(`${BASE}/sessions/current`)).data,

  openSession: async (kind: CashKind, openingFloat: number | null, key?: string): Promise<CashSession> => {
    const body: Record<string, unknown> = { kind };
    if (openingFloat !== null && openingFloat > 0) body.opening_float = openingFloat;
    return (await apiClient.post<{ session: CashSession }>(`${BASE}/sessions/open`, body, idem(key))).data.session;
  },

  closeSession: async (kind: CashKind, notes?: string): Promise<CashSession> =>
    (await apiClient.post<{ session: CashSession }>(`${BASE}/sessions/close`, { kind, notes: notes || null })).data
      .session,

  remit: async (sessionId: string, input: CashTenderInput & { notes?: string }, key?: string) =>
    (
      await apiClient.post<{ session: CashSession; replayed: boolean }>(
        `${BASE}/sessions/${sessionId}/remit`,
        { ...tender(input), notes: input.notes || null },
        idem(key),
      )
    ).data,

  remitQr: async (sessionId: string): Promise<CashRemitQr> =>
    (await apiClient.get<CashRemitQr>(`${BASE}/sessions/${sessionId}/remit-qr`)).data,

  getSession: async (sessionId: string): Promise<CashSessionDetail> =>
    (await apiClient.get<CashSessionDetail>(`${BASE}/sessions/${sessionId}`)).data,

  getQueue: async (params: CashQueueParams = {}): Promise<CashQueuePage> => {
    const search = new URLSearchParams();
    (params.status ?? []).forEach((s) => search.append('status', s));
    if (params.kind) search.set('kind', params.kind);
    if (params.site) search.set('site', params.site);
    if (params.cursor) search.set('cursor', params.cursor);
    search.set('limit', String(params.limit ?? 25));
    return (await apiClient.get<CashQueuePage>(`${BASE}/remittances?${search.toString()}`)).data;
  },

  lookup: async (payload: string): Promise<CashSessionDetail> =>
    (await apiClient.post<CashSessionDetail>(`${BASE}/remittances/lookup`, { payload })).data,

  count: async (
    sessionId: string,
    input: CashTenderInput & { justification?: string },
    key?: string,
  ): Promise<CashCountResult> =>
    (
      await apiClient.post<CashCountResult>(
        `${BASE}/sessions/${sessionId}/count`,
        { ...tender(input), justification: input.justification || null },
        idem(key),
      )
    ).data,

  resolve: async (sessionId: string, justification: string): Promise<CashCountResult> =>
    (await apiClient.post<CashCountResult>(`${BASE}/sessions/${sessionId}/resolve`, { justification })).data,

  liftBlock: async (agentId: string, kind: CashKind, reason: string) =>
    (await apiClient.post<Record<string, unknown>>(`${BASE}/blocks/${agentId}/lift`, { kind, reason })).data,

  downloadArqueo: async (sessionId: string): Promise<{ blob: Blob; fileName: string }> => {
    const response = await apiClient.get(`${BASE}/sessions/${sessionId}/arqueo.pdf`, { responseType: 'blob' });
    const disposition = (response.headers?.['content-disposition'] as string | undefined) || '';
    const match = disposition.match(/filename="?([^";\n]+)"?/);
    return { blob: response.data as Blob, fileName: match?.[1] || `arqueo_${sessionId}.pdf` };
  },

  getStats: async (params: CashStatsParams = {}): Promise<CashStats> => {
    const query: Record<string, string> = {};
    for (const [k, v] of Object.entries(params)) if (v) query[k] = String(v);
    return (await apiClient.get<CashStats>(`${BASE}/stats`, { params: query })).data;
  },
};

/** Save a blob through a temporary link (arqueo PDF, exports). */
export function saveBlob(blob: Blob, fileName: string): void {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = fileName;
  a.rel = 'noopener noreferrer';
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
