/**
 * Hooks of the bank deposit and reconciliation screens (F4). Business codes
 * (detail string) are translated through treasury.bank.errors.codes.<CODE>.
 * Every mutation invalidates the whole `treasury-bank` cache: a statement
 * match moves a deposit, a deposit frees or takes cash sessions.
 */

import { useEffect, useState } from 'react';
import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useLocale, useTranslations } from 'next-intl';
import { useToast } from '@/hooks/use-toast';
import { extractApiError } from '@/core/api/errors';
import { getAuthData } from '@/core/auth/storage';
import { bankApi } from '../services/bankApi';
import type {
  DepositCreateInput,
  DepositFilters,
  DepositSendInput,
  LineFilters,
  LineMatchInput,
  LineStatusInput,
} from '../types/bank';
import { bankErrorCode } from '../utils/bank';
import { useBlobDownload, useSignedUrlOpener } from './useSignedDocument';

export const BANK_KEY = 'treasury-bank';
const DEPOSIT_SUMMARY_KEY = [BANK_KEY, 'deposit-summary'];
const ELIGIBLE_KEY = [BANK_KEY, 'eligible-sessions'];
const DEPOSITS_KEY = [BANK_KEY, 'deposits'];
const DEPOSIT_KEY = [BANK_KEY, 'deposit'];
const RECO_SUMMARY_KEY = [BANK_KEY, 'reconciliation-summary'];
const ACCOUNTS_KEY = [BANK_KEY, 'accounts'];
const STATEMENTS_KEY = [BANK_KEY, 'statements'];
const LINES_KEY = [BANK_KEY, 'lines'];

type Locale = 'es' | 'fr' | 'en';

/** Permission held by the signed-in user (UI hint only — the API re-checks). */
export function useHasPermission(permission: string): boolean {
  const [has, setHas] = useState(false);
  useEffect(() => {
    setHas(!!getAuthData()?.user?.permissions?.includes(permission));
  }, [permission]);
  return has;
}

export function useBankErrorMessage() {
  const locale = useLocale() as Locale;
  const t = useTranslations('treasury.bank');
  return (error: unknown): string => {
    const info = extractApiError(error, locale);
    if (info.isNetworkError) return t('errors.network');
    const code = bankErrorCode(info.message);
    if (code) return t(`errors.codes.${code}`);
    if (info.status === 403) return t('errors.forbidden');
    if (info.status === 422) return t('errors.invalid');
    return info.message || t('errors.generic');
  };
}

function useErrorToast() {
  const { toast } = useToast();
  const t = useTranslations('treasury.bank');
  const message = useBankErrorMessage();
  return (error: unknown) => toast({ title: t('errors.title'), description: message(error), variant: 'destructive' });
}

// ------------------------------------------------------------ deposits (read)

export function useDepositSummary() {
  return useQuery({ queryKey: DEPOSIT_SUMMARY_KEY, queryFn: bankApi.getDepositSummary, staleTime: 30_000, refetchInterval: 120_000 });
}

export function useEligibleSessions(enabled = true) {
  return useQuery({ queryKey: ELIGIBLE_KEY, queryFn: bankApi.getEligibleSessions, enabled, staleTime: 30_000, refetchInterval: 120_000 });
}

export function useDepositCarriers(entity: string | null) {
  return useQuery({
    queryKey: [BANK_KEY, 'deposit-carriers', entity],
    queryFn: () => bankApi.getDepositCarriers(entity as string),
    enabled: !!entity,
    staleTime: 5 * 60_000,
  });
}

export function useDepositAccounts(entity: string | null) {
  return useQuery({
    queryKey: [BANK_KEY, 'deposit-accounts', entity],
    queryFn: () => bankApi.getDepositAccounts(entity as string),
    enabled: !!entity,
    staleTime: 5 * 60_000,
  });
}

export function useDeposits(filters: DepositFilters, page: number, pageSize = 25) {
  const q = filters.q.trim();
  return useQuery({
    queryKey: [...DEPOSITS_KEY, filters.status, q, page, pageSize],
    queryFn: () => bankApi.listDeposits({ status: filters.status, q, limit: pageSize, offset: (page - 1) * pageSize }),
    placeholderData: keepPreviousData,
    refetchInterval: 60_000,
  });
}

export function useDeposit(id: string | null) {
  return useQuery({ queryKey: [...DEPOSIT_KEY, id], queryFn: () => bankApi.getDeposit(id as string), enabled: !!id });
}

// ------------------------------------------------------------ mutations

function useBankMutation<TVars, TResult = unknown>(
  fn: (vars: TVars) => Promise<TResult>,
  successKey: string | ((result: TResult) => string),
  onDone?: (result: TResult) => void,
) {
  const { toast } = useToast();
  const t = useTranslations('treasury.bank');
  const onError = useErrorToast();
  const qc = useQueryClient();
  const invalidate = () => qc.invalidateQueries({ queryKey: [BANK_KEY] });
  return useMutation({
    mutationFn: fn,
    onSuccess: (result) => {
      toast({ title: t(typeof successKey === 'function' ? successKey(result) : successKey) });
      invalidate();
      onDone?.(result);
    },
    onError: (error) => {
      onError(error);
      // A refusal (status changed, session taken) means the screen is stale.
      invalidate();
    },
  });
}

export function useCreateDeposit(onCreated?: (id: string) => void) {
  return useBankMutation((input: DepositCreateInput) => bankApi.createDeposit(input), 'toast.created', (r) => onCreated?.(r.id));
}

export function useSendDeposit() {
  return useBankMutation(
    ({ id, input }: { id: string; input: DepositSendInput }) => bankApi.sendDeposit(id, input),
    (r) => (r.matched ? 'toast.sentMatched' : 'toast.sent'),
  );
}

export function useConfirmDeposit() {
  return useBankMutation(
    ({ id, amount, note }: { id: string; amount: number; note: string }) => bankApi.confirmDeposit(id, amount, note),
    (r) => (r.status === 'discrepancy' ? 'toast.confirmedDiscrepancy' : 'toast.confirmed'),
  );
}

export function useResolveDeposit() {
  return useBankMutation(({ id, note }: { id: string; note: string }) => bankApi.resolveDeposit(id, note), 'toast.resolved');
}

export function useCancelDeposit() {
  return useBankMutation(({ id, note }: { id: string; note: string }) => bankApi.cancelDeposit(id, note), 'toast.cancelled');
}

/** Scanned slip (signed URL, new tab) and internal slip PDF download. */
export function useDepositDocuments() {
  const onError = useErrorToast();
  const openSlip = useSignedUrlOpener(bankApi.getSlipUrl, onError);
  const slipPdf = useBlobDownload((id: string) => bankApi.downloadSlipPdf(id), onError);
  return { openSlip, slipPdf };
}

// ------------------------------------------------------------ reconciliation

export function useReconciliationSummary() {
  return useQuery({ queryKey: RECO_SUMMARY_KEY, queryFn: bankApi.getReconciliationSummary, staleTime: 30_000, refetchInterval: 120_000 });
}

export function useBankAccounts() {
  return useQuery({ queryKey: ACCOUNTS_KEY, queryFn: bankApi.getBankAccounts, staleTime: 5 * 60_000 });
}

export function useStatements(accountId: string | null, page: number, pageSize = 25) {
  return useQuery({
    queryKey: [...STATEMENTS_KEY, accountId, page, pageSize],
    queryFn: () => bankApi.listStatements({ account_id: accountId, limit: pageSize, offset: (page - 1) * pageSize }),
    placeholderData: keepPreviousData,
  });
}

export function useStatementLines(filters: LineFilters, page: number, pageSize = 25) {
  const q = filters.q.trim();
  return useQuery({
    queryKey: [...LINES_KEY, filters.status, filters.direction, filters.account_id, q, page, pageSize],
    queryFn: () =>
      bankApi.listLines({
        status: filters.status,
        direction: filters.direction,
        account_id: filters.account_id,
        q,
        limit: pageSize,
        offset: (page - 1) * pageSize,
      }),
    placeholderData: keepPreviousData,
    refetchInterval: 60_000,
  });
}

export function useLineCandidates(lineId: string | null, enabled = true) {
  return useQuery({
    queryKey: [...LINES_KEY, 'candidates', lineId],
    queryFn: () => bankApi.getCandidates(lineId as string),
    enabled: !!lineId && enabled,
  });
}

/**
 * Import of a statement file. No toast on success: the dialog shows the
 * result (statements, lines, auto-matched, continuity) in place.
 */
export function useImportStatement() {
  const onError = useErrorToast();
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (file: File) => bankApi.importStatement(file),
    onSuccess: () => qc.invalidateQueries({ queryKey: [BANK_KEY] }),
    onError,
  });
}

export function useMatchLine() {
  return useBankMutation(
    ({ lineId, input }: { lineId: string; input: LineMatchInput }) => bankApi.matchLine(lineId, input),
    (r) => (r.deposit_status === 'discrepancy' ? 'toast.matchedDiscrepancy' : 'toast.matched'),
  );
}

export function useSetLineStatus() {
  return useBankMutation(
    ({ lineId, input }: { lineId: string; input: LineStatusInput }) => bankApi.setLineStatus(lineId, input),
    (r) => `toast.${r.match_status}`,
  );
}
