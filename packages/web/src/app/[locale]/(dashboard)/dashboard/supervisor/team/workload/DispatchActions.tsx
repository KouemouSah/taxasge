'use client';

/**
 * Supervisor dispatch actions (P8-6b), in the workload page header:
 * - "Rebalance": POST /supervisor/workload/rebalance (moves files from
 *   overloaded to underloaded competent agents; 409 while another run holds
 *   the lock), result listed in a dialog;
 * - "Dispatch failures (N)": GET /supervisor/dead-letters, retry per item.
 * Each button appears only when the API says the caller may use it.
 */

import React, { useState } from 'react';
import { useTranslations } from 'next-intl';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { AlertOctagon, Loader2, RotateCcw, Scale } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import apiClient from '@/core/api/client';
import { getApiErrorInfo, getApiErrorMessage } from '@/core/api/errors';

export interface DeadLetterItem {
  id: string;
  service_request_id: string | null;
  request_reference: string | null;
  workflow_code: string | null;
  entity_code: string | null;
  retry_count: number;
  max_retries: number | null;
  last_error: string | null;
  updated_at: string | null;
}

export interface DeadLetterPage {
  items: DeadLetterItem[];
  total: number;
  can_retry: boolean;
  can_rebalance: boolean;
}

export interface RebalanceResult {
  reassignments_made: number;
  details: { from_agent_name: string; to_agent_name: string; request_id: string; workflow_code: string }[];
  message: string;
}

export const DEAD_LETTERS_QUERY_KEY = ['supervisor', 'dead-letters'] as const;

export function DispatchActions({ onRebalanced }: { onRebalanced?: () => void }) {
  const t = useTranslations('supervisor.dispatch');
  const tCommon = useTranslations('common');
  const queryClient = useQueryClient();
  const [confirmOpen, setConfirmOpen] = useState(false);
  const [result, setResult] = useState<RebalanceResult | null>(null);
  const [failuresOpen, setFailuresOpen] = useState(false);

  const { data } = useQuery<DeadLetterPage>({
    queryKey: DEAD_LETTERS_QUERY_KEY,
    queryFn: async () => (await apiClient.get('/supervisor/dead-letters')).data,
    refetchInterval: 60000,
  });

  const rebalance = useMutation({
    mutationFn: async () => (await apiClient.post('/supervisor/workload/rebalance')).data as RebalanceResult,
    onSuccess: (res) => {
      setConfirmOpen(false);
      setResult(res);
      onRebalanced?.();
    },
    onError: (err: unknown) => {
      setConfirmOpen(false);
      if (getApiErrorInfo(err).status === 409) toast.warning(t('rebalanceBusy'));
      else toast.error(getApiErrorMessage(err, tCommon('error'), tCommon));
    },
  });

  const retry = useMutation({
    mutationFn: async (id: string) => (await apiClient.post(`/supervisor/dead-letters/${id}/retry`)).data,
    onSuccess: () => {
      toast.success(t('retried'));
      queryClient.invalidateQueries({ queryKey: DEAD_LETTERS_QUERY_KEY });
    },
    onError: (err: unknown) => {
      queryClient.invalidateQueries({ queryKey: DEAD_LETTERS_QUERY_KEY });
      toast.error(getApiErrorMessage(err, tCommon('error'), tCommon));
    },
  });

  const total = data?.total ?? 0;
  const failures = data?.items ?? [];

  return (
    <>
      {data?.can_rebalance && (
        <Button variant="outline" size="sm" className="h-7 gap-1.5 text-xs" onClick={() => setConfirmOpen(true)}>
          <Scale className="h-3 w-3" />
          {t('rebalance')}
        </Button>
      )}
      {total > 0 && (
        <Button
          variant="outline"
          size="sm"
          className="h-7 gap-1.5 text-xs text-destructive"
          onClick={() => setFailuresOpen(true)}
        >
          <AlertOctagon className="h-3 w-3" />
          {t('failures')}
          <Badge variant="destructive" className="h-4 px-1 text-[10px]">{total}</Badge>
        </Button>
      )}

      {/* Rebalance confirmation */}
      <Dialog open={confirmOpen} onOpenChange={setConfirmOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('rebalanceTitle')}</DialogTitle>
            <DialogDescription>{t('rebalanceDescription')}</DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button variant="outline" onClick={() => setConfirmOpen(false)}>{tCommon('cancel')}</Button>
            <Button onClick={() => rebalance.mutate()} disabled={rebalance.isPending}>
              {rebalance.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {t('rebalanceConfirm')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Rebalance result */}
      <Dialog open={result !== null} onOpenChange={(open) => { if (!open) setResult(null); }}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>{t('resultTitle')}</DialogTitle>
            <DialogDescription>
              {result && result.reassignments_made > 0
                ? t('resultMoved', { count: result.reassignments_made })
                : t('resultNone')}
            </DialogDescription>
          </DialogHeader>
          {result && result.details.length > 0 && (
            <ul className="max-h-64 space-y-1 overflow-auto text-sm" aria-label={t('resultTitle')}>
              {result.details.map((d) => (
                <li key={d.request_id} className="flex justify-between gap-2 border-b py-1">
                  <span className="truncate">{d.from_agent_name} → {d.to_agent_name}</span>
                  <span className="text-muted-foreground">{d.workflow_code}</span>
                </li>
              ))}
            </ul>
          )}
          <DialogFooter>
            <Button onClick={() => setResult(null)}>{tCommon('close')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Dispatch failures */}
      <Dialog open={failuresOpen} onOpenChange={setFailuresOpen}>
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle>{t('failuresTitle')}</DialogTitle>
            <DialogDescription>
              {t('failuresDescription', { total, shown: failures.length })}
            </DialogDescription>
          </DialogHeader>
          {failures.length === 0 && (
            <p className="py-6 text-center text-sm text-muted-foreground">{t('failuresNone')}</p>
          )}
          <ul className="max-h-[60vh] space-y-2 overflow-auto" aria-label={t('failuresTitle')}>
            {failures.map((item) => (
              <li key={item.id} className="flex items-start justify-between gap-3 rounded-md border p-2 text-sm">
                <div className="min-w-0">
                  <p className="font-medium">{item.request_reference || item.service_request_id || '—'}</p>
                  <p className="text-xs text-muted-foreground">
                    {[item.workflow_code, item.entity_code].filter(Boolean).join(' · ')}
                    {' · '}
                    {t('attempts', { count: item.retry_count })}
                  </p>
                  {item.last_error && (
                    <p className="mt-1 truncate text-xs text-destructive" title={item.last_error}>{item.last_error}</p>
                  )}
                </div>
                {data?.can_retry && (
                  <Button
                    size="sm"
                    variant="outline"
                    disabled={retry.isPending}
                    onClick={() => retry.mutate(item.id)}
                    aria-label={t('retryItem', { reference: item.request_reference || item.id })}
                  >
                    <RotateCcw className="h-3 w-3 mr-1" />
                    {t('retry')}
                  </Button>
                )}
              </li>
            ))}
          </ul>
          <DialogFooter>
            <Button variant="outline" onClick={() => setFailuresOpen(false)}>{tCommon('close')}</Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}
