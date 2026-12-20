/**
 * Inspections Hooks - React Query mutations + queries
 */

import { useQuery, useMutation, useQueryClient, useInfiniteQuery } from '@tanstack/react-query';
import {
  inspectionsApi,
  type CreateInspectionRequest,
  type UpdateInspectionRequest,
  type CompleteInspectionRequest,
  type MiseEnDemeureRequest,
  type SealProposeRequest,
  type SealApproveRequest,
  type FieldCollectRequest,
  type CancelInspectionRequest,
  type SealLiftRequest,
} from './inspections-api';
import { verificationApi } from '@modules/verification/services/verification-api';
import { appConfig } from '@core/config/app';
import { getItem, setItem } from '@core/storage/mmkv';
import type {
  InspectionListFilters,
  InspectionListResponse,
  LicenseObligation,
  MissionTargetsResponse,
} from '@modules/inspections/types/inspection.types';

const KEYS = {
  list: ['inspections', 'list'] as const,
  detail: (id: string) => ['inspections', 'detail', id] as const,
  stats: ['inspections', 'stats'] as const,
  obligations: (licenseId: string) => ['inspections', 'obligations', licenseId] as const,
  myMissions: ['missions', 'mine'] as const,
  targets: (missionId: string) => ['missions', 'targets', missionId] as const,
};

/** Offline copy of an itinerary (encrypted MMKV): the field has weak
 * coverage, the agent must keep their ordered list without network. */
export const itineraryCacheKey = (missionId: string) => `mission_targets_${missionId}`;

export function readCachedItinerary(missionId: string): MissionTargetsResponse | undefined {
  return getItem<MissionTargetsResponse>(itineraryCacheKey(missionId)) ?? undefined;
}

/** Agent: today's / upcoming missions (zones, target, progress, team). */
export function useMyMissions(enabled = true) {
  return useQuery({
    queryKey: KEYS.myMissions,
    queryFn: () => inspectionsApi.myMissions(),
    enabled,
    staleTime: 60_000,
  });
}

/** M7: the agent's ordered companies of a mission. Served from the offline
 * copy first, refreshed from the API when reachable; every fresh answer
 * replaces the copy. */
export function useMissionTargets(missionId: string | undefined) {
  return useQuery({
    queryKey: KEYS.targets(missionId ?? ''),
    queryFn: async () => {
      const data = await inspectionsApi.missionTargets(missionId as string);
      setItem(itineraryCacheKey(missionId as string), data);
      return data;
    },
    enabled: !!missionId,
    initialData: () => (missionId ? readCachedItinerary(missionId) : undefined),
    initialDataUpdatedAt: 0, // always revalidate the offline copy
    staleTime: 60_000,
    retry: 1,
  });
}

/** Agent: start (active) / end (completed) my participation in a mission. */
export function useUpdateMyMissionStatus() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ missionId, status }: { missionId: string; status: 'active' | 'completed' }) =>
      inspectionsApi.updateMyMissionStatus(missionId, status),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: KEYS.myMissions });
    },
  });
}

// ---------------------------------------------------------------------------
// Queries
// ---------------------------------------------------------------------------

/** Paginated inspection list with infinite scroll */
export function useInspectionList(filters?: Omit<InspectionListFilters, 'page'>) {
  return useInfiniteQuery<InspectionListResponse>({
    queryKey: [...KEYS.list, filters],
    queryFn: ({ pageParam }) =>
      inspectionsApi.list({ ...filters, page: pageParam as number, page_size: 20 }),
    initialPageParam: 1,
    getNextPageParam: (lastPage) => {
      const totalPages = Math.ceil(lastPage.total / lastPage.page_size);
      return lastPage.page < totalPages ? lastPage.page + 1 : undefined;
    },
    staleTime: appConfig.cache.inspections,
  });
}

/** Single inspection detail */
export function useInspectionDetail(id: string) {
  return useQuery({
    queryKey: KEYS.detail(id),
    queryFn: () => inspectionsApi.detail(id),
    enabled: !!id,
    staleTime: 30_000,
  });
}

/**
 * Load obligations for an inspection's license.
 * Uses the verify endpoint which filters by agent's entity fee_type.
 * Only unpaid obligations are returned (status != 'paid').
 */
export function useInspectionObligations(licenseId: string | undefined) {
  return useQuery({
    queryKey: KEYS.obligations(licenseId ?? ''),
    queryFn: async (): Promise<LicenseObligation[]> => {
      if (!licenseId) return [];
      const data = await verificationApi.verifyByLicenseId(licenseId);
      // Only obligations this agent may act on: open (pending/overdue — an
      // instalment-plan obligation is paid through its plan) and in scope.
      return data.obligations.filter(
        (o) => (o.status === 'pending' || o.status === 'overdue') && !o.agent_restricted,
      );
    },
    enabled: !!licenseId,
    staleTime: 60_000,
  });
}

// ---------------------------------------------------------------------------
// Mutations
// ---------------------------------------------------------------------------

function useInvalidateAll(id?: string) {
  const qc = useQueryClient();
  return () => {
    qc.invalidateQueries({ queryKey: KEYS.list });
    qc.invalidateQueries({ queryKey: ['dashboard'] });
    // M7: an inspection closes its itinerary target (DB trigger).
    qc.invalidateQueries({ queryKey: ['missions', 'targets'] });
    if (id) qc.invalidateQueries({ queryKey: KEYS.detail(id) });
  };
}

/**
 * Create inspection mutation.
 * @param idempotencyKey Optional — pass a stable UUID (useRef) for safe retries.
 */
export function useCreateInspection(idempotencyKey?: string) {
  const invalidate = useInvalidateAll();
  return useMutation({
    mutationFn: (data: CreateInspectionRequest) =>
      inspectionsApi.create(data, idempotencyKey),
    onSuccess: invalidate,
  });
}

export function useUpdateInspection(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (data: UpdateInspectionRequest) => inspectionsApi.update(id, data),
    onSuccess: (updated) => {
      qc.setQueryData(KEYS.detail(id), updated);
    },
  });
}

export function useCompleteInspection(id: string) {
  const invalidate = useInvalidateAll(id);
  return useMutation({
    mutationFn: (data?: CompleteInspectionRequest) => inspectionsApi.complete(id, data),
    onSuccess: invalidate,
  });
}

export function useMiseEnDemeure(id: string) {
  const invalidate = useInvalidateAll(id);
  return useMutation({
    mutationFn: (data: MiseEnDemeureRequest) => inspectionsApi.miseEnDemeure(id, data),
    onSuccess: invalidate,
  });
}

export function useProposeSeal(id: string) {
  const invalidate = useInvalidateAll(id);
  return useMutation({
    mutationFn: (data: SealProposeRequest) => inspectionsApi.seal(id, data),
    onSuccess: invalidate,
  });
}

export function useApproveSeal(id: string) {
  const invalidate = useInvalidateAll(id);
  return useMutation({
    mutationFn: (data: SealApproveRequest) => inspectionsApi.sealApprove(id, data),
    onSuccess: invalidate,
  });
}

export function useLiftSeal(id: string) {
  const invalidate = useInvalidateAll(id);
  return useMutation({
    mutationFn: (data: SealLiftRequest) => inspectionsApi.sealLift(id, data),
    onSuccess: invalidate,
  });
}

export function useCancelInspection(id: string) {
  const invalidate = useInvalidateAll(id);
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (data: CancelInspectionRequest) => inspectionsApi.cancel(id, data),
    onSuccess: () => {
      invalidate();
      qc.invalidateQueries({ queryKey: KEYS.myMissions });
    },
  });
}

/**
 * Collect payment mutation.
 * @param idempotencyKey CRITICAL — pass a stable UUID (useRef) to make retries
 *   safe against double-charge on unstable field networks (OWASP A04).
 */
export function useCollectPayment(id: string, idempotencyKey?: string) {
  const invalidate = useInvalidateAll(id);
  return useMutation({
    mutationFn: (data: FieldCollectRequest) =>
      inspectionsApi.collect(id, data, idempotencyKey),
    onSuccess: invalidate,
  });
}

export function useUploadPhoto(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ formData, onProgress }: { formData: FormData; onProgress?: (p: number) => void }) =>
      inspectionsApi.uploadPhoto(id, formData, onProgress),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: KEYS.detail(id) });
    },
  });
}

export function useDeletePhoto(id: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (photoIndex: number) => inspectionsApi.deletePhoto(id, photoIndex),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: KEYS.detail(id) });
    },
  });
}
