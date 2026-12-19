/**
 * Hooks of the collection / providers / review screens (F1, F2, F6).
 * Business codes (detail string) are translated through
 * treasuryCollection.errors.codes.<CODE>; anything else shows the API text.
 */

import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useLocale, useTranslations } from 'next-intl';
import { useToast } from '@/hooks/use-toast';
import { extractApiError } from '@/core/api/errors';
import { collectionApi } from '../services/collectionApi';
import type { AccountCreateInput, AccountUpdateInput, ReviewResolveInput, RoutingInput } from '../types/collection';
import { knownErrorCode } from '../utils/collection';

export const COLLECTION_OVERVIEW_KEY = 'treasury-collection-overview';
export const PAYMENT_PROVIDERS_KEY = 'treasury-payment-providers';
export const GATEWAY_REVIEW_KEY = 'treasury-gateway-review';

type Locale = 'es' | 'fr' | 'en';

export function useCollectionErrorMessage() {
  const locale = useLocale() as Locale;
  const t = useTranslations('treasuryCollection');
  return (error: unknown): string => {
    const info = extractApiError(error, locale);
    if (info.isNetworkError) return t('errors.network');
    const code = knownErrorCode(info.message);
    return code ? t(`errors.codes.${code}`) : info.message;
  };
}

function useErrorToast() {
  const { toast } = useToast();
  const t = useTranslations('treasuryCollection');
  const message = useCollectionErrorMessage();
  return (error: unknown) =>
    toast({ title: t('errors.title'), description: message(error), variant: 'destructive' });
}

export function useCollectionOverview() {
  return useQuery({
    queryKey: [COLLECTION_OVERVIEW_KEY],
    queryFn: collectionApi.getOverview,
    staleTime: 60_000,
  });
}

function useOverviewMutation<TVars>(fn: (vars: TVars) => Promise<unknown>, successKey: string) {
  const qc = useQueryClient();
  const { toast } = useToast();
  const t = useTranslations('treasuryCollection');
  const onError = useErrorToast();
  return useMutation({
    mutationFn: fn,
    onSuccess: () => {
      toast({ title: t(successKey) });
      qc.invalidateQueries({ queryKey: [COLLECTION_OVERVIEW_KEY] });
    },
    onError,
  });
}

export function useCreateAccount() {
  return useOverviewMutation((input: AccountCreateInput) => collectionApi.createAccount(input), 'toast.accountCreated');
}

export function useUpdateAccount() {
  return useOverviewMutation(
    ({ id, input }: { id: string; input: AccountUpdateInput }) => collectionApi.updateAccount(id, input),
    'toast.accountUpdated',
  );
}

export function useSetRouting() {
  return useOverviewMutation((input: RoutingInput) => collectionApi.setRouting(input), 'toast.routingUpdated');
}

export function usePaymentProviders() {
  return useQuery({ queryKey: [PAYMENT_PROVIDERS_KEY], queryFn: collectionApi.getProviders, staleTime: 60_000 });
}

export function useGatewayReviews(openOnly: boolean, page: number, pageSize = 20) {
  return useQuery({
    queryKey: [GATEWAY_REVIEW_KEY, openOnly, page, pageSize],
    queryFn: () => collectionApi.getReviews({ openOnly, page, pageSize }),
    placeholderData: keepPreviousData,
    refetchInterval: 60_000,
  });
}

/** Open reviews count for the supervisor dashboard badge (1 row fetched). */
export function useOpenReviewCount(enabled = true) {
  return useQuery({
    queryKey: [GATEWAY_REVIEW_KEY, 'count'],
    queryFn: async () => (await collectionApi.getReviews({ openOnly: true, page: 1, pageSize: 1 })).total,
    enabled,
    retry: false,
    refetchInterval: 120_000,
  });
}

export function useResolveReview() {
  const qc = useQueryClient();
  const { toast } = useToast();
  const t = useTranslations('treasuryCollection');
  const onError = useErrorToast();
  return useMutation({
    mutationFn: ({ id, input }: { id: string; input: ReviewResolveInput }) => collectionApi.resolveReview(id, input),
    onSuccess: () => {
      toast({ title: t('toast.reviewResolved') });
      qc.invalidateQueries({ queryKey: [GATEWAY_REVIEW_KEY] });
    },
    onError,
  });
}
