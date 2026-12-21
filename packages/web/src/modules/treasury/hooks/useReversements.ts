/**
 * Hooks of the reversement screens (F3). Business codes (detail string) are
 * translated through treasury.reversements.errors.codes.<CODE>.
 */

import { useEffect, useState } from 'react';
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useLocale, useTranslations } from 'next-intl';
import { useToast } from '@/hooks/use-toast';
import { extractApiError } from '@/core/api/errors';
import { reversementApi } from '../services/reversementApi';
import type {
  ReversementBatchDetail,
  ReversementBatchFilters,
  ReversementCreateInput,
  ReversementExecuteInput,
  ReversementPolicyInput,
} from '../types/reversement';
import { LINES_PAGE_SIZE, reversementErrorCode } from '../utils/reversement';

export const REVERSEMENT_KEY = 'treasury-reversements';
const PENDING_KEY = [REVERSEMENT_KEY, 'pending'];
const SUMMARY_KEY = [REVERSEMENT_KEY, 'summary'];
const BATCHES_KEY = [REVERSEMENT_KEY, 'batches'];
const DETAIL_KEY = [REVERSEMENT_KEY, 'detail'];
const POLICIES_KEY = [REVERSEMENT_KEY, 'policies'];

type Locale = 'es' | 'fr' | 'en';

export function useReversementErrorMessage() {
  const locale = useLocale() as Locale;
  const t = useTranslations('treasury.reversements');
  return (error: unknown): string => {
    const info = extractApiError(error, locale);
    if (info.isNetworkError) return t('errors.network');
    const code = reversementErrorCode(info.message);
    if (code) return t(`errors.codes.${code}`);
    if (info.status === 403) return t('errors.forbidden');
    return info.message;
  };
}

function useErrorToast() {
  const { toast } = useToast();
  const t = useTranslations('treasury.reversements');
  const message = useReversementErrorMessage();
  return (error: unknown) => toast({ title: t('errors.title'), description: message(error), variant: 'destructive' });
}

export function useReversementPending() {
  return useQuery({ queryKey: PENDING_KEY, queryFn: reversementApi.getPending, staleTime: 30_000, refetchInterval: 120_000 });
}

/** KPI summary: counts / amounts per status and overdue (one call, scoped like /batches). */
export function useReversementSummary(enabled = true) {
  return useQuery({
    queryKey: SUMMARY_KEY,
    queryFn: reversementApi.getSummary,
    enabled,
    staleTime: 30_000,
    refetchInterval: 120_000,
  });
}

export function useReversementBatches(filters: ReversementBatchFilters, page: number, pageSize = 25) {
  const q = filters.q.trim();
  return useQuery({
    queryKey: [...BATCHES_KEY, filters.status, filters.beneficiary, q, page, pageSize],
    queryFn: () =>
      reversementApi.listBatches({
        status: filters.status,
        beneficiary: filters.beneficiary,
        q,
        limit: pageSize,
        offset: (page - 1) * pageSize,
      }),
    placeholderData: keepPreviousData,
    refetchInterval: 60_000,
  });
}

/**
 * One page of the lines of a batch (server pagination). Page 1 reuses the
 * lines embedded in the detail (first 100) — no extra request.
 */
export function useReversementLines(
  detail: Pick<ReversementBatchDetail, 'id' | 'lines' | 'lines_total'>,
  page: number,
  pageSize = LINES_PAGE_SIZE,
) {
  const offset = (page - 1) * pageSize;
  const embedded = offset + pageSize <= detail.lines.length || detail.lines.length >= detail.lines_total;
  const query = useQuery({
    queryKey: [...DETAIL_KEY, detail.id, 'lines', page, pageSize],
    queryFn: () => reversementApi.getLines(detail.id, pageSize, offset),
    enabled: !embedded,
    placeholderData: keepPreviousData,
  });
  if (embedded) {
    return {
      items: detail.lines.slice(offset, offset + pageSize),
      total: detail.lines_total,
      isLoading: false,
      error: null as unknown,
      refetch: query.refetch,
    };
  }
  return {
    items: query.data?.items ?? [],
    total: query.data?.total ?? detail.lines_total,
    isLoading: query.isLoading,
    error: query.error as unknown,
    refetch: query.refetch,
  };
}

export function useReversementBatch(id: string | null) {
  return useQuery({
    queryKey: [...DETAIL_KEY, id],
    queryFn: () => reversementApi.getBatch(id as string),
    enabled: !!id,
  });
}

export function useReversementSourceAccounts(entity: string, enabled: boolean) {
  return useQuery({
    queryKey: [REVERSEMENT_KEY, 'source-accounts', entity],
    queryFn: () => reversementApi.getSourceAccounts(entity),
    enabled,
    staleTime: 5 * 60_000,
  });
}

function useInvalidateAll() {
  const qc = useQueryClient();
  return () => qc.invalidateQueries({ queryKey: [REVERSEMENT_KEY] });
}

function useReversementMutation<TVars, TResult = unknown>(
  fn: (vars: TVars) => Promise<TResult>,
  successKey: string,
  onDone?: (result: TResult) => void,
) {
  const { toast } = useToast();
  const t = useTranslations('treasury.reversements');
  const onError = useErrorToast();
  const invalidate = useInvalidateAll();
  return useMutation({
    mutationFn: fn,
    onSuccess: (result) => {
      toast({ title: t(successKey) });
      invalidate();
      onDone?.(result);
    },
    onError: (error) => {
      onError(error);
      // A refusal (status changed, shares changed) means the screen is stale.
      invalidate();
    },
  });
}

export function useCreateReversementBatch(onCreated?: (id: string) => void) {
  return useReversementMutation(
    (input: ReversementCreateInput) => reversementApi.createBatch(input),
    'toast.created',
    (r) => onCreated?.(r.id),
  );
}

export type SimpleAction = 'refresh' | 'submit' | 'approve';

export function useSimpleBatchAction(action: SimpleAction) {
  return useReversementMutation((id: string) => reversementApi[action](id), `toast.${action}`);
}

export function useReturnBatch() {
  return useReversementMutation(
    ({ id, reason }: { id: string; reason: string }) => reversementApi.sendBack(id, reason),
    'toast.return',
  );
}

export function useCancelBatch() {
  return useReversementMutation(
    ({ id, reason }: { id: string; reason: string }) => reversementApi.cancel(id, reason),
    'toast.cancel',
  );
}

export function useConfirmBatch() {
  return useReversementMutation(
    ({ id, note }: { id: string; note: string | null }) => reversementApi.confirm(id, note),
    'toast.confirm',
  );
}

export function useExecuteBatch() {
  return useReversementMutation(
    ({ id, input }: { id: string; input: ReversementExecuteInput }) => reversementApi.execute(id, input),
    'toast.execute',
  );
}

export function useReversementPolicies(enabled = true) {
  return useQuery({ queryKey: POLICIES_KEY, queryFn: reversementApi.getPolicies, enabled, staleTime: 60_000 });
}

export function useSetReversementPolicy() {
  return useReversementMutation(
    ({ entityCode, input }: { entityCode: string; input: ReversementPolicyInput }) =>
      reversementApi.setPolicy(entityCode, input),
    'toast.policy',
  );
}

/** Proof link and document downloads (errors go through the toast). */
export function useReversementDocuments() {
  const onError = useErrorToast();
  const proofMutation = useMutation({
    mutationFn: ({ id }: { id: string; win: Window | null }) => reversementApi.getProofUrl(id),
    onSuccess: (url, { win }) => {
      if (win) win.location.href = url;
      // Popup refused at click time: last try, never navigating away from the app.
      else window.open(url, '_blank', 'noopener,noreferrer');
    },
    onError: (error, { win }) => {
      win?.close();
      onError(error);
    },
  });
  /**
   * Opens the tab synchronously in the click (popup blockers allow it), then
   * points it at the short-lived signed URL; opener cut (noopener).
   */
  const openProof = {
    isPending: proofMutation.isPending,
    mutate: (id: string) => {
      const win = window.open('', '_blank');
      if (win) win.opener = null;
      proofMutation.mutate({ id, win });
    },
  };
  const download = useMutation({
    mutationFn: ({ id, doc }: { id: string; doc: Parameters<typeof reversementApi.downloadDocument>[1] }) =>
      reversementApi.downloadDocument(id, doc),
    onSuccess: ({ blob, fileName }) => {
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = fileName;
      a.rel = 'noopener noreferrer';
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    },
    onError,
  });
  return { openProof, download };
}

/** Value settled for `delay` ms (search box → query). */
export function useDebouncedValue<T>(value: T, delay = 300): T {
  const [settled, setSettled] = useState(value);
  useEffect(() => {
    const id = setTimeout(() => setSettled(value), delay);
    return () => clearTimeout(id);
  }, [value, delay]);
  return settled;
}
