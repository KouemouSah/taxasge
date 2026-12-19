/**
 * Cash module hooks (phase E): agent drawer, supervisor remittance queue,
 * count / resolve / lift, reports. Business errors (CASH_* codes, 423
 * blocked, 409 conflicts) are shown with the backend's translated message.
 */

import { useInfiniteQuery, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useLocale, useTranslations } from 'next-intl';
import { useToast } from '@/hooks/use-toast';
import { extractApiError } from '@/core/api/errors';
import { cashApi, saveBlob } from '../services/cashApi';
import type {
  CashCountResult,
  CashKind,
  CashQueuePage,
  CashQueueParams,
  CashSessionStatus,
  CashStatsParams,
  CashTenderInput,
} from '../types/cash';

export const CASH_CURRENT_KEY = 'treasury-cash-current';
export const CASH_QUEUE_KEY = 'treasury-cash-queue';
export const CASH_SESSION_KEY = 'treasury-cash-session';
export const CASH_STATS_KEY = 'treasury-cash-stats';

type Locale = 'es' | 'fr' | 'en';

function useCashErrorToast() {
  const { toast } = useToast();
  const locale = useLocale() as Locale;
  const t = useTranslations('treasuryCash');
  return (error: unknown) => {
    const info = extractApiError(error, locale);
    toast({
      title: t('errors.title'),
      description: info.isNetworkError ? t('errors.network') : info.message,
      variant: 'destructive',
    });
  };
}

/**
 * The caller's drawers, block status and the configured denominations.
 * `quiet`: used by supervisors only for the denominations — a 403 (no
 * cash_session.manage) is expected there, so no retry and no polling.
 */
export function useCashCurrent(enabled = true, quiet = false) {
  return useQuery({
    queryKey: [CASH_CURRENT_KEY],
    queryFn: cashApi.getCurrent,
    enabled,
    staleTime: 15_000,
    refetchInterval: quiet ? false : 60_000,
    retry: quiet ? false : 2,
  });
}

export function useCashSession(sessionId: string | null) {
  return useQuery({
    queryKey: [CASH_SESSION_KEY, sessionId],
    queryFn: () => cashApi.getSession(sessionId as string),
    enabled: !!sessionId,
    staleTime: 10_000,
  });
}

export function useCashQueue(params: { status: CashSessionStatus[]; kind?: CashKind; site?: string }) {
  return useInfiniteQuery<CashQueuePage, Error>({
    queryKey: [CASH_QUEUE_KEY, params.status.join(','), params.kind ?? 'any', params.site ?? 'any'],
    queryFn: ({ pageParam }) =>
      cashApi.getQueue({ ...params, cursor: (pageParam as string | null) ?? null, limit: 25 } as CashQueueParams),
    initialPageParam: null,
    getNextPageParam: (last) => last.next_cursor ?? undefined,
    staleTime: 15_000,
    refetchInterval: 30_000,
  });
}

export function useCashStats(params: CashStatsParams) {
  return useQuery({
    queryKey: [CASH_STATS_KEY, params],
    queryFn: () => cashApi.getStats(params),
    staleTime: 60_000,
  });
}

/** Agent actions on the own drawer. */
export function useCashAgentActions() {
  const qc = useQueryClient();
  const onError = useCashErrorToast();
  const { toast } = useToast();
  const t = useTranslations('treasuryCash');
  const refresh = () => qc.invalidateQueries({ queryKey: [CASH_CURRENT_KEY] });

  const open = useMutation({
    mutationFn: (v: { kind: CashKind; openingFloat: number | null; key: string }) =>
      cashApi.openSession(v.kind, v.openingFloat, v.key),
    onSuccess: () => {
      refresh();
      toast({ title: t('agent.opened') });
    },
    onError,
  });

  const close = useMutation({
    mutationFn: (v: { kind: CashKind; notes?: string }) => cashApi.closeSession(v.kind, v.notes),
    onSuccess: () => {
      refresh();
      toast({ title: t('agent.closed') });
    },
    onError,
  });

  const remit = useMutation({
    mutationFn: (v: { sessionId: string; input: CashTenderInput & { notes?: string }; key: string }) =>
      cashApi.remit(v.sessionId, v.input, v.key),
    onSuccess: () => {
      refresh();
      toast({ title: t('agent.remitted') });
    },
    onError,
  });

  return { open, close, remit };
}

/** Supervisor actions: count, resolve, lift a block. */
export function useCashSupervisorActions() {
  const qc = useQueryClient();
  const onError = useCashErrorToast();
  const { toast } = useToast();
  const t = useTranslations('treasuryCash');
  const refresh = (sessionId?: string) => {
    qc.invalidateQueries({ queryKey: [CASH_QUEUE_KEY] });
    qc.invalidateQueries({ queryKey: [CASH_STATS_KEY] });
    if (sessionId) qc.invalidateQueries({ queryKey: [CASH_SESSION_KEY, sessionId] });
  };
  const announce = (r: CashCountResult) =>
    toast({
      title: r.booked ? t('supervisor.booked') : t('supervisor.discrepancy'),
      variant: r.booked ? 'default' : 'destructive',
    });

  const count = useMutation({
    mutationFn: (v: { sessionId: string; input: CashTenderInput & { justification?: string }; key: string }) =>
      cashApi.count(v.sessionId, v.input, v.key),
    onSuccess: (r, v) => {
      refresh(v.sessionId);
      announce(r);
    },
    onError,
  });

  const resolve = useMutation({
    mutationFn: (v: { sessionId: string; justification: string }) => cashApi.resolve(v.sessionId, v.justification),
    onSuccess: (r, v) => {
      refresh(v.sessionId);
      announce(r);
    },
    onError,
  });

  const lift = useMutation({
    mutationFn: (v: { agentId: string; kind: CashKind; reason: string }) =>
      cashApi.liftBlock(v.agentId, v.kind, v.reason),
    onSuccess: () => {
      refresh();
      toast({ title: t('supervisor.lifted') });
    },
    onError,
  });

  const lookup = useMutation({
    mutationFn: (payload: string) => cashApi.lookup(payload),
    onError,
  });

  return { count, resolve, lift, lookup };
}

/** Arqueo PDF download (booked drawers). */
export function useArqueoDownload() {
  const onError = useCashErrorToast();
  return useMutation({
    mutationFn: (sessionId: string) => cashApi.downloadArqueo(sessionId),
    onSuccess: ({ blob, fileName }) => saveBlob(blob, fileName),
    onError,
  });
}
