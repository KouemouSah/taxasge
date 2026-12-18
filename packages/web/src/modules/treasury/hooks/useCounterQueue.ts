/**
 * Counter queue hooks (phase D): shared queue, claim lease, lookup by scan.
 *
 * @module treasury/hooks
 */

import { useEffect, useRef, useState } from 'react';
import { useInfiniteQuery, useMutation, useQueryClient } from '@tanstack/react-query';
import { useTranslations } from 'next-intl';
import { useToast } from '@/hooks/use-toast';
import { treasuryApi } from '../services/api';
import type { ClaimResult, QueueItem, QueueMethod, QueuePage, QueueSite } from '../types/queue';
import { errorDetail, errorStatus, leaseRemainingMs, shouldRenewLease } from '../utils/queue';
import { PENDING_PAYMENTS_QUERY_KEY } from './usePendingPayments';

export const COUNTER_QUEUE_QUERY_KEY = 'treasury-counter-queue';

const PAGE_SIZE = 25;

export function useCounterQueue(params: { site: QueueSite; method?: QueueMethod; enabled?: boolean }) {
  const { site, method, enabled = true } = params;
  return useInfiniteQuery<QueuePage, Error>({
    queryKey: [COUNTER_QUEUE_QUERY_KEY, site, method ?? 'any'],
    queryFn: ({ pageParam }) =>
      treasuryApi.getQueue({ site, method, cursor: (pageParam as string | null) ?? null, limit: PAGE_SIZE }),
    initialPageParam: null,
    getNextPageParam: (last) => last.nextCursor ?? undefined,
    enabled,
    staleTime: 15 * 1000,
    refetchInterval: 30 * 1000,
  });
}

/**
 * Queue actions with translated error toasts.
 * 404 (lookup) / 409 (held by another, too many claims) / 400 (not claimable)
 * are expected at a counter and are reported, never thrown to the page.
 */
export function useQueueActions() {
  const queryClient = useQueryClient();
  const { toast } = useToast();
  const t = useTranslations('treasuryQueue');

  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: [COUNTER_QUEUE_QUERY_KEY] });
    queryClient.invalidateQueries({ queryKey: [PENDING_PAYMENTS_QUERY_KEY] });
  };

  const report = (error: unknown, fallbackKey: string) => {
    const status = errorStatus(error);
    const key =
      status === 404 ? 'errors.notFound'
        : status === 409 ? 'errors.conflict'
          : status === 400 ? 'errors.notClaimable'
            : status === 403 ? 'errors.forbidden'
              : fallbackKey;
    toast({
      title: t(key),
      description: errorDetail(error) ?? undefined,
      variant: 'destructive',
    });
  };

  const lookup = useMutation<QueueItem[], unknown, string>({
    mutationFn: (q) => treasuryApi.lookupQueue(q),
    onError: (error) => report(error, 'errors.lookupFailed'),
  });

  const claim = useMutation<ClaimResult, unknown, string>({
    mutationFn: (paymentId) => treasuryApi.claimPayment(paymentId),
    onSuccess: invalidate,
    onError: (error) => {
      invalidate();
      report(error, 'errors.claimFailed');
    },
  });

  const next = useMutation<QueueItem | null, unknown, { site: QueueSite; method?: QueueMethod }>({
    mutationFn: ({ site, method }) => treasuryApi.claimNext(site, method),
    onSuccess: (item) => {
      invalidate();
      if (!item) toast({ title: t('queueEmpty') });
    },
    onError: (error) => report(error, 'errors.claimFailed'),
  });

  const renew = useMutation<ClaimResult, unknown, string>({
    mutationFn: (paymentId) => treasuryApi.renewClaim(paymentId),
    onError: (error) => {
      invalidate();
      report(error, 'errors.renewFailed');
    },
  });

  const release = useMutation<unknown, unknown, string>({
    mutationFn: (paymentId) => treasuryApi.releaseClaim(paymentId),
    onSettled: invalidate,
  });

  return { lookup, claim, next, renew, release, invalidate };
}

/**
 * Lease countdown. Calls `onRenew` once when less than 2 minutes remain,
 * only while the tab is visible (an unattended screen lets the lease lapse,
 * which returns the payment to the shared queue).
 */
export function useLeaseTimer(params: {
  expiresAt: string | null | undefined;
  onRenew: () => void;
  enabled?: boolean;
}): number {
  const { expiresAt, onRenew, enabled = true } = params;
  const [now, setNow] = useState(() => Date.now());
  const renewRequestedFor = useRef<string | null>(null);
  const onRenewRef = useRef(onRenew);
  onRenewRef.current = onRenew;

  useEffect(() => {
    if (!enabled || !expiresAt) return undefined;
    const tick = () => setNow(Date.now());
    const id = window.setInterval(tick, 1000);
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearInterval(id);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [enabled, expiresAt]);

  const remaining = leaseRemainingMs(expiresAt, now);

  useEffect(() => {
    if (!enabled || !expiresAt) return;
    if (typeof document !== 'undefined' && document.visibilityState !== 'visible') return;
    if (!shouldRenewLease(remaining)) return;
    // One renewal per lease value: a new expiresAt re-arms it.
    if (renewRequestedFor.current === expiresAt) return;
    renewRequestedFor.current = expiresAt;
    onRenewRef.current();
  }, [enabled, expiresAt, remaining]);

  return remaining;
}
