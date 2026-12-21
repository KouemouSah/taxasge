/**
 * Collection accounts / routing / providers (F2, F6) and gateway review
 * queue (F1).
 *
 * BACKEND:
 *  - /api/v1/treasury/collection/* (payments/api/collection_routes.py),
 *    including method-routes (method → provider routing, F6b)
 *  - /api/v1/webhooks/transactions/review[/{id}/resolve] (webhooks/api/webhook_routes.py)
 */

import apiClient from '@/core/api/client';
import type {
  AccountCreateInput,
  AccountUpdateInput,
  CollectionOverview,
  EntityBankAccount,
  GatewayReviewPage,
  PaymentMethodRoute,
  PaymentMethodRouteInput,
  PaymentProviderStatus,
  ReviewResolveInput,
  RoutingInput,
} from '../types/collection';

const BASE = '/treasury/collection';

export const collectionApi = {
  getOverview: async (): Promise<CollectionOverview> =>
    (await apiClient.get<CollectionOverview>(`${BASE}/overview`)).data,

  createAccount: async (input: AccountCreateInput): Promise<EntityBankAccount> =>
    (await apiClient.post<EntityBankAccount>(`${BASE}/accounts`, input)).data,

  updateAccount: async (id: string, input: AccountUpdateInput): Promise<EntityBankAccount> =>
    (await apiClient.patch<EntityBankAccount>(`${BASE}/accounts/${encodeURIComponent(id)}`, input)).data,

  setRouting: async (input: RoutingInput): Promise<RoutingInput> =>
    (await apiClient.put<RoutingInput>(`${BASE}/routing`, input)).data,

  getProviders: async (): Promise<PaymentProviderStatus[]> =>
    (await apiClient.get<{ providers: PaymentProviderStatus[] }>(`${BASE}/providers`)).data.providers,

  getMethodRoutes: async (): Promise<PaymentMethodRoute[]> =>
    (await apiClient.get<{ routes: PaymentMethodRoute[] }>(`${BASE}/method-routes`)).data.routes,

  setMethodRoute: async (input: PaymentMethodRouteInput): Promise<PaymentMethodRoute[]> =>
    (await apiClient.put<{ routes: PaymentMethodRoute[] }>(`${BASE}/method-routes`, input)).data.routes,

  getReviews: async (params: { openOnly: boolean; page: number; pageSize: number }): Promise<GatewayReviewPage> =>
    (
      await apiClient.get<GatewayReviewPage>('/webhooks/transactions/review', {
        params: { open_only: params.openOnly, page: params.page, page_size: params.pageSize },
      })
    ).data,

  resolveReview: async (id: string, input: ReviewResolveInput): Promise<unknown> =>
    (await apiClient.post(`/webhooks/transactions/review/${encodeURIComponent(id)}/resolve`, input)).data,
};
