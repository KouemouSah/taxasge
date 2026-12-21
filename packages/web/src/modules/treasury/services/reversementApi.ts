/**
 * Reversements (phase F3).
 *
 * BACKEND: /api/v1/treasury/reversements/* (payments/api/reversement_routes.py)
 * Error details are stable codes (see REVERSEMENT_ERROR_CODES).
 */

import apiClient from '@/core/api/client';
import type {
  ReversementBatchDetail,
  ReversementBatchPage,
  ReversementCreateInput,
  ReversementCreateResult,
  ReversementDocument,
  ReversementExecuteInput,
  ReversementLinePage,
  ReversementPending,
  ReversementPolicyInput,
  ReversementPolicyRow,
  ReversementSourceAccount,
  ReversementStatus,
  ReversementSummary,
} from '../types/reversement';
import { SEARCH_MAX } from '../utils/reversement';

const BASE = '/treasury/reversements';
const batchUrl = (id: string) => `${BASE}/batches/${encodeURIComponent(id)}`;

export interface BatchListParams {
  status?: ReversementStatus | null;
  beneficiary?: string | null;
  q?: string | null;
  limit: number;
  offset: number;
}

const DOCUMENT_PATH: Record<ReversementDocument, { path: string; params?: Record<string, string>; ext: string }> = {
  'transfer-order': { path: 'transfer-order', ext: 'pdf' },
  'statement-pdf': { path: 'statement', params: { format: 'pdf' }, ext: 'pdf' },
  'statement-xlsx': { path: 'statement', params: { format: 'xlsx' }, ext: 'xlsx' },
};

export const reversementApi = {
  getPending: async (): Promise<ReversementPending> =>
    (await apiClient.get<ReversementPending>(`${BASE}/pending`)).data,

  getSummary: async (): Promise<ReversementSummary> =>
    (await apiClient.get<ReversementSummary>(`${BASE}/summary`)).data,

  listBatches: async ({ status, beneficiary, q, limit, offset }: BatchListParams): Promise<ReversementBatchPage> => {
    const search = (q || '').trim().slice(0, SEARCH_MAX);
    return (
      await apiClient.get<ReversementBatchPage>(`${BASE}/batches`, {
        params: {
          ...(status ? { status } : {}),
          ...(beneficiary ? { beneficiary } : {}),
          ...(search ? { q: search } : {}),
          limit,
          offset,
        },
      })
    ).data;
  },

  getLines: async (id: string, limit: number, offset: number): Promise<ReversementLinePage> =>
    (await apiClient.get<ReversementLinePage>(`${batchUrl(id)}/lines`, { params: { limit, offset } })).data,

  getBatch: async (id: string): Promise<ReversementBatchDetail> =>
    (await apiClient.get<ReversementBatchDetail>(batchUrl(id))).data,

  createBatch: async (input: ReversementCreateInput): Promise<ReversementCreateResult> =>
    (await apiClient.post<ReversementCreateResult>(`${BASE}/batches`, input)).data,

  refresh: async (id: string) => (await apiClient.post(`${batchUrl(id)}/refresh`)).data,
  submit: async (id: string) => (await apiClient.post(`${batchUrl(id)}/submit`)).data,
  approve: async (id: string) => (await apiClient.post(`${batchUrl(id)}/approve`)).data,
  sendBack: async (id: string, reason: string) => (await apiClient.post(`${batchUrl(id)}/return`, { reason })).data,
  cancel: async (id: string, reason: string) => (await apiClient.post(`${batchUrl(id)}/cancel`, { reason })).data,
  confirm: async (id: string, note: string | null) =>
    (await apiClient.post(`${batchUrl(id)}/confirm`, { note: note || null })).data,

  execute: async (id: string, input: ReversementExecuteInput) => {
    const form = new FormData();
    form.append('transfer_reference', input.transfer_reference);
    form.append('value_date', input.value_date);
    if (input.source_account_id) form.append('source_account_id', input.source_account_id);
    form.append('proof', input.proof, input.proof.name);
    return (
      await apiClient.post(`${batchUrl(id)}/execute`, form, { headers: { 'Content-Type': 'multipart/form-data' } })
    ).data;
  },

  /** Short-lived signed URL of the execution proof. */
  getProofUrl: async (id: string): Promise<string> =>
    (await apiClient.get<{ url: string; expires_in: number }>(`${batchUrl(id)}/proof`)).data.url,

  downloadDocument: async (id: string, doc: ReversementDocument): Promise<{ blob: Blob; fileName: string }> => {
    const spec = DOCUMENT_PATH[doc];
    const response = await apiClient
      .get(`${batchUrl(id)}/${spec.path}`, { params: spec.params, responseType: 'blob' })
      .catch(async (error: { response?: { data?: unknown } }) => {
        // A blob error body hides the business code: parse it back to JSON.
        const data = error?.response?.data;
        if (data instanceof Blob) {
          try {
            error.response!.data = JSON.parse(await data.text());
          } catch {
            /* not JSON: keep the HTTP status fallback */
          }
        }
        throw error;
      });
    const disposition = (response.headers?.['content-disposition'] as string | undefined) || '';
    const match = disposition.match(/filename="?([^";\n]+)"?/);
    return { blob: response.data as Blob, fileName: match?.[1] || `reversement-${id}.${spec.ext}` };
  },

  getSourceAccounts: async (entity: string): Promise<ReversementSourceAccount[]> =>
    (
      await apiClient.get<{ items: ReversementSourceAccount[] }>(`${BASE}/source-accounts`, { params: { entity } })
    ).data.items,

  getPolicies: async (): Promise<ReversementPolicyRow[]> =>
    (await apiClient.get<{ items: ReversementPolicyRow[] }>(`${BASE}/policies`)).data.items,

  setPolicy: async (entityCode: string, input: ReversementPolicyInput) =>
    (await apiClient.put(`${BASE}/policies/${encodeURIComponent(entityCode)}`, input)).data,
};
