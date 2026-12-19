/**
 * Field cash hooks (phase E).
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { cashApi } from './cash-api';
import type { Billetage } from './cash-utils';

const KEYS = {
  current: ['cash', 'current'] as const,
  queue: ['cash', 'queue'] as const,
  session: (id: string | null) => ['cash', 'session', id] as const,
};

export function useFieldCash(enabled = true) {
  return useQuery({ queryKey: KEYS.current, queryFn: cashApi.current, enabled, staleTime: 30_000 });
}

export function useRemitQr(sessionId: string | null) {
  return useQuery({
    queryKey: ['cash', 'remit-qr', sessionId],
    queryFn: () => cashApi.remitQr(sessionId as string),
    enabled: !!sessionId,
    staleTime: 5 * 60_000,
  });
}

export function useCashQueue(enabled = true) {
  return useQuery({ queryKey: KEYS.queue, queryFn: cashApi.queue, enabled, staleTime: 30_000 });
}

export function useCashSession(sessionId: string | null) {
  return useQuery({
    queryKey: KEYS.session(sessionId),
    queryFn: () => cashApi.session(sessionId as string),
    enabled: !!sessionId,
  });
}

function useInvalidateCash() {
  const qc = useQueryClient();
  return () => {
    qc.invalidateQueries({ queryKey: ['cash'] });
    qc.invalidateQueries({ queryKey: ['supervisor'] });
    qc.invalidateQueries({ queryKey: ['dashboard'] });
  };
}

export function useCloseFieldCash() {
  const invalidate = useInvalidateCash();
  return useMutation({ mutationFn: () => cashApi.close(), onSuccess: invalidate });
}

export function useRemitFieldCash() {
  const invalidate = useInvalidateCash();
  return useMutation({
    mutationFn: (v: { sessionId: string; billetage: Billetage; key: string }) =>
      cashApi.remit(v.sessionId, v.billetage, v.key),
    onSuccess: invalidate,
  });
}

export function useLookupRemittance() {
  return useMutation({ mutationFn: (payload: string) => cashApi.lookup(payload) });
}

export function useCountRemittance() {
  const invalidate = useInvalidateCash();
  return useMutation({
    mutationFn: (v: { sessionId: string; billetage: Billetage; justification: string; key: string }) =>
      cashApi.count(v.sessionId, v.billetage, v.justification, v.key),
    onSuccess: invalidate,
  });
}

export function useResolveRemittance() {
  const invalidate = useInvalidateCash();
  return useMutation({
    mutationFn: (v: { sessionId: string; justification: string }) => cashApi.resolve(v.sessionId, v.justification),
    onSuccess: invalidate,
  });
}
