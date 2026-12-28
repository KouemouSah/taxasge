'use client';

/**
 * Pending Escalations Page - Supervisor View (P8-6a)
 * Server-side pagination and filters (workflow, site, escalating agent,
 * priority, SLA state), SLA badge, split view: list + detail with actions.
 *
 * @route /[locale]/dashboard/supervisor/escalations/pending
 */

import React, { useState, useRef, useCallback, useEffect } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import { useQuery, useMutation, useQueryClient, keepPreviousData } from '@tanstack/react-query';
import { Card, CardContent } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { Input } from '@/components/ui/input';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { Checkbox } from '@/components/ui/checkbox';
import {
  Loader2,
  AlertCircle,
  AlertTriangle,
  ArrowLeft,
  Search,
  RefreshCw,
  CheckCircle,
  UserCheck,
  Clock,
  ThumbsUp,
  XCircle,
  ChevronLeft,
  ChevronRight,
  FilterX,
} from 'lucide-react';
import apiClient from '@/core/api/client';
import { getApiErrorInfo, getApiErrorMessage } from '@/core/api/errors';
import Link from 'next/link';
import { useSearchParams } from 'next/navigation';
import { toast } from 'sonner';
import { formatDistanceToNow } from 'date-fns';
import { es, fr, enUS } from 'date-fns/locale';
import type { Escalation, AgentListItem } from '../../types';
import { getPriorityLevel, PRIORITY_COLORS } from '../../types';
import {
  canHandleEscalation,
  pruneEscalationSelection,
  selectableEscalationIds,
} from '../../escalation-four-eyes';
import {
  EMPTY_ESCALATION_FILTERS,
  ESCALATION_PAGE_SIZE,
  SLA_BADGE,
  activeFilterCount,
  escalationQueryParams,
  hoursLeft,
  isStaleConflict,
  pageCount,
  type EscalationFacets,
  type EscalationFilters,
  type EscalationPage,
} from '../../escalations-query';

const ALL = '__all__';

export default function PendingEscalationsPage() {
  const locale = useLocale();
  const queryClient = useQueryClient();
  const t = useTranslations('supervisor');
  const tCommon = useTranslations('common');

  const dateLocale = locale === 'es' ? es : locale === 'fr' ? fr : enUS;

  // ?search= opens the list on one file (link of a staff notification, P8-6c)
  const urlSearch = useSearchParams()?.get('search') ?? '';
  const [searchInput, setSearchInput] = useState(urlSearch);
  const [filters, setFilters] = useState<EscalationFilters>({ ...EMPTY_ESCALATION_FILTERS, search: urlSearch });
  useEffect(() => {
    if (urlSearch) setSearchInput(urlSearch);
  }, [urlSearch]);
  const [page, setPage] = useState(1);
  const [selectedEscalation, setSelectedEscalation] = useState<Escalation | null>(null);
  const [isResolveDialogOpen, setIsResolveDialogOpen] = useState(false);
  const [isReassignDialogOpen, setIsReassignDialogOpen] = useState(false);
  const [isApproveDialogOpen, setIsApproveDialogOpen] = useState(false);
  const [isRejectDialogOpen, setIsRejectDialogOpen] = useState(false);
  const [resolutionNotes, setResolutionNotes] = useState('');
  const [approveNotes, setApproveNotes] = useState('');
  const [rejectionReason, setRejectionReason] = useState('');
  const [selectedAgentId, setSelectedAgentId] = useState('');
  const [selectedIds, setSelectedIds] = useState<Set<string>>(new Set());
  const [isBulkDialogOpen, setIsBulkDialogOpen] = useState(false);
  const [bulkAction, setBulkAction] = useState<'resolve' | 'approve' | 'reject' | 'assign' | null>(null);
  const [bulkNotes, setBulkNotes] = useState('');

  // Focus management: ref to a stable element for focus restoration after dialogs close
  const refreshBtnRef = useRef<HTMLButtonElement>(null);
  const restoreFocus = useCallback(() => {
    // After dialog close, return focus to the refresh button (always present)
    requestAnimationFrame(() => refreshBtnRef.current?.focus());
  }, []);

  // Search is debounced; any filter change goes back to the first page
  useEffect(() => {
    const id = setTimeout(() => {
      setFilters((f) => (f.search === searchInput ? f : { ...f, search: searchInput }));
      setPage(1);
    }, 350);
    return () => clearTimeout(id);
  }, [searchInput]);

  const setFilter = <K extends keyof EscalationFilters>(key: K, value: EscalationFilters[K]) => {
    setFilters((f) => ({ ...f, [key]: value }));
    setPage(1);
  };

  const resetFilters = () => {
    setSearchInput('');
    setFilters(EMPTY_ESCALATION_FILTERS);
    setPage(1);
  };

  // GET /supervisor/escalations — paginated and filtered server-side
  const { data, isLoading, isFetching, isError, error, refetch } = useQuery<EscalationPage>({
    queryKey: ['supervisor', 'escalations', 'pending', filters, page],
    queryFn: async () => {
      const response = await apiClient.get('/supervisor/escalations', {
        params: escalationQueryParams('pending', filters, page),
      });
      return response.data;
    },
    placeholderData: keepPreviousData,
    refetchInterval: 30000, // Refresh every 30 seconds
  });

  // GET /supervisor/escalations/facets — only the values that return something
  const { data: facets } = useQuery<EscalationFacets>({
    queryKey: ['supervisor', 'escalations', 'facets', 'pending'],
    queryFn: async () => {
      const response = await apiClient.get('/supervisor/escalations/facets', {
        params: { status_filter: 'pending' },
      });
      return response.data;
    },
    refetchInterval: 60000,
  });

  // Fetch available agents for reassignment - uses GET /supervisor/agents
  const { data: agents } = useQuery<AgentListItem[]>({
    queryKey: ['supervisor', 'agents', 'available'],
    queryFn: async () => {
      const response = await apiClient.get('/supervisor/agents', {
        params: { include_unavailable: false }
      });
      return response.data;
    },
    enabled: isReassignDialogOpen,
  });

  const escalations = data?.items;
  const total = data?.total ?? 0;
  const pages = pageCount(total, ESCALATION_PAGE_SIZE);

  // Past the last page after actions: step back
  useEffect(() => {
    if (data && page > 1 && data.items.length === 0 && total > 0) setPage(pageCount(total));
  }, [data, page, total]);

  // Keep the detail pane on a visible row (first one by default)
  useEffect(() => {
    if (!escalations) return;
    if (escalations.length === 0) {
      if (selectedEscalation) setSelectedEscalation(null);
      return;
    }
    const current = selectedEscalation && escalations.find((e) => e.queue_id === selectedEscalation.queue_id);
    if (!current) setSelectedEscalation(escalations[0]);
    else if (current !== selectedEscalation) setSelectedEscalation(current);
  }, [escalations, selectedEscalation]);

  // A decided or moved escalation (404/409) refreshes the list instead of
  // leaving a stale row; the backend message is already translated.
  const onActionError = (err: unknown) => {
    const info = getApiErrorInfo(err);
    if (isStaleConflict(info.status)) {
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'escalations'] });
      toast.warning(t('escalations.staleRefreshed'), { description: info.message });
      return;
    }
    toast.error(getApiErrorMessage(err, tCommon('error'), tCommon));
  };

  // Resolve escalation mutation - uses POST /supervisor/escalations/{queue_id}/resolve
  const resolveMutation = useMutation({
    mutationFn: async ({ queueId, notes }: { queueId: string; notes: string }) => {
      const response = await apiClient.post(`/supervisor/escalations/${queueId}/resolve`, {
        resolution_notes: notes,
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'escalations'] });
      setIsResolveDialogOpen(false);
      setResolutionNotes('');
      toast.success(t('escalations.resolved'));
      restoreFocus();
    },
    onError: onActionError,
  });

  // Assign escalation mutation - uses POST /supervisor/escalations/{queue_id}/assign
  const assignMutation = useMutation({
    mutationFn: async ({ queueId, agentId }: { queueId: string; agentId: string }) => {
      const response = await apiClient.post(`/supervisor/escalations/${queueId}/assign`, null, {
        params: { agent_id: agentId }
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'escalations'] });
      setIsReassignDialogOpen(false);
      setSelectedAgentId('');
      toast.success(t('escalations.assigned'));
      restoreFocus();
    },
    onError: onActionError,
  });

  // Approve escalation directly — POST /supervisor/escalations/{queue_id}/approve
  const approveMutation = useMutation({
    mutationFn: async ({ queueId, notes }: { queueId: string; notes: string }) => {
      const response = await apiClient.post(`/supervisor/escalations/${queueId}/approve`, {
        notes: notes || null,
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'escalations'] });
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'dashboard'] });
      setIsApproveDialogOpen(false);
      setApproveNotes('');
      toast.success(t('escalations.approved'));
      restoreFocus();
    },
    onError: onActionError,
  });

  // Reject escalation directly — POST /supervisor/escalations/{queue_id}/reject
  const rejectMutation = useMutation({
    mutationFn: async ({ queueId, reason }: { queueId: string; reason: string }) => {
      const response = await apiClient.post(`/supervisor/escalations/${queueId}/reject`, {
        rejection_reason: reason,
      });
      return response.data;
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'escalations'] });
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'dashboard'] });
      setIsRejectDialogOpen(false);
      setRejectionReason('');
      toast.success(t('escalations.rejected'));
      restoreFocus();
    },
    onError: onActionError,
  });

  // Bulk action mutation
  const bulkMutation = useMutation({
    mutationFn: async ({ action, ids, notes }: { action: string; ids: string[]; notes: string }) => {
      const body: Record<string, unknown> = {
        request_ids: ids,
        action,
      };
      if (action === 'resolve') body.resolution_notes = notes;
      if (action === 'approve') body.notes = notes || undefined;
      if (action === 'reject') body.rejection_reason = notes;
      const response = await apiClient.post('/supervisor/escalations/bulk-action', body);
      return response.data;
    },
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'escalations'] });
      queryClient.invalidateQueries({ queryKey: ['supervisor', 'dashboard'] });
      setIsBulkDialogOpen(false);
      setSelectedIds(new Set());
      setBulkAction(null);
      setBulkNotes('');
      if (data.failed?.length > 0) {
        toast.warning(t('escalations.bulkPartial', { processed: data.processed, failed: data.failed.length }));
      } else {
        toast.success(t('escalations.bulkSuccess', { count: data.processed }));
      }
      restoreFocus();
    },
    onError: onActionError,
  });

  // The server returns the filtered page: what is shown is what is listed
  const filteredEscalations = escalations;

  // Bulk actions cover only the visible rows the caller may handle: never a
  // filtered-out row, never the caller's own escalation (four-eyes, P8-3).
  const selectableIds = selectableEscalationIds(filteredEscalations);
  const activeSelection = pruneEscalationSelection(selectedIds, filteredEscalations);

  const toggleSelect = (id: string) => {
    setSelectedIds(prev => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const toggleSelectAll = () => {
    if (selectableIds.length === 0) return;
    if (activeSelection.size === selectableIds.length) {
      setSelectedIds(new Set());
    } else {
      setSelectedIds(new Set(selectableIds));
    }
  };

  const slaLabel = (esc: Escalation) => {
    const left = hoursLeft(esc.expires_at);
    const state = esc.sla_state ?? 'ok';
    return (
      <Badge className={SLA_BADGE[state]} title={t('escalations.slaHint')}>
        {t(`escalations.sla.${state}`)}
        {left !== null && ` · ${t('escalations.hoursLeft', { hours: left })}`}
      </Badge>
    );
  };

  // Loading state
  if (isLoading) {
    return (
      <div className="flex items-center justify-center min-h-[400px]">
        <div className="text-center space-y-4">
          <Loader2 className="h-10 w-10 animate-spin text-primary mx-auto" />
          <p className="text-muted-foreground">{tCommon('loading')}</p>
        </div>
      </div>
    );
  }

  // Error state
  if (isError) {
    return (
      <Card className="border-destructive/50">
        <CardContent className="pt-6 space-y-3">
          <p className="flex items-center gap-2 font-semibold text-destructive">
            <AlertCircle className="h-5 w-5" />
            {tCommon('error')}
          </p>
          <p className="text-sm text-muted-foreground">
            {getApiErrorMessage(error, tCommon('errorGeneric'), tCommon)}
          </p>
          <Button variant="outline" onClick={() => refetch()}>
            {tCommon('retry')}
          </Button>
        </CardContent>
      </Card>
    );
  }

  const selected = selectedEscalation;
  const canHandleSelected = canHandleEscalation(selected);
  const nFilters = activeFilterCount({ ...filters, search: searchInput });

  return (
    <div className="flex flex-col gap-3 h-[calc(100vh-7rem)] min-h-[520px]">
      {/* Header + filters (one band) */}
      <div className="flex flex-wrap items-center gap-2">
        <Link href={`/${locale}/dashboard/supervisor`}>
          <Button variant="ghost" size="icon" aria-label={tCommon('back')}>
            <ArrowLeft className="h-4 w-4" />
          </Button>
        </Link>
        <h1 className="text-xl font-bold tracking-tight flex items-center gap-2 mr-2">
          <AlertTriangle className="h-5 w-5 text-warning" />
          {t('nav.pendingEscalations')}
          <Badge variant={total > 0 ? 'destructive' : 'secondary'}>{total}</Badge>
          {facets && facets.sla.overdue > 0 && (
            <Badge className={SLA_BADGE.overdue}>
              {t('escalations.overdueCount', { count: facets.sla.overdue })}
            </Badge>
          )}
        </h1>
        <div className="relative flex-1 min-w-[180px]">
          <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
          <Input
            placeholder={t('escalations.searchPlaceholder')}
            value={searchInput}
            onChange={(e) => setSearchInput(e.target.value)}
            className="pl-9 h-9"
            aria-label={t('escalations.searchPlaceholder')}
          />
        </div>
        <Select value={filters.slaState || ALL} onValueChange={(v) => setFilter('slaState', v === ALL ? '' : (v as EscalationFilters['slaState']))}>
          <SelectTrigger className="w-[150px] h-9" aria-label={t('escalations.slaFilter')}>
            <SelectValue placeholder={t('escalations.slaFilter')} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t('escalations.slaFilter')}: {tCommon('all')}</SelectItem>
            {(['overdue', 'warning', 'ok'] as const).map((s) => (
              <SelectItem key={s} value={s}>
                {t(`escalations.sla.${s}`)} ({facets?.sla[s] ?? 0})
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={filters.priority || ALL} onValueChange={(v) => setFilter('priority', v === ALL ? '' : (v as EscalationFilters['priority']))}>
          <SelectTrigger className="w-[140px] h-9" aria-label={t('escalations.priority')}>
            <SelectValue placeholder={t('escalations.priority')} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t('escalations.priority')}: {tCommon('all')}</SelectItem>
            {(['URGENT', 'HIGH', 'NORMAL', 'LOW'] as const).map((p) => (
              <SelectItem key={p} value={p}>
                {t(`escalations.priorityValues.${p}`)} ({facets?.priorities[p] ?? 0})
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        <Select value={filters.workflowCode || ALL} onValueChange={(v) => setFilter('workflowCode', v === ALL ? '' : v)}>
          <SelectTrigger className="w-[190px] h-9" aria-label={t('escalations.caseType')}>
            <SelectValue placeholder={t('escalations.caseType')} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t('escalations.caseType')}: {tCommon('all')}</SelectItem>
            {facets?.workflows.map((w) => (
              <SelectItem key={w.value} value={w.value}>
                {t.has(`workflowNames.${w.value}`) ? t(`workflowNames.${w.value}`) : w.label} ({w.count})
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {(facets?.sites.length ?? 0) > 1 && (
          <Select value={filters.locationId || ALL} onValueChange={(v) => setFilter('locationId', v === ALL ? '' : v)}>
            <SelectTrigger className="w-[170px] h-9" aria-label={t('escalations.site')}>
              <SelectValue placeholder={t('escalations.site')} />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value={ALL}>{t('escalations.site')}: {tCommon('all')}</SelectItem>
              {facets?.sites.map((s) => (
                <SelectItem key={s.value} value={s.value}>{s.label} ({s.count})</SelectItem>
              ))}
            </SelectContent>
          </Select>
        )}
        <Select value={filters.escalatedBy || ALL} onValueChange={(v) => setFilter('escalatedBy', v === ALL ? '' : v)}>
          <SelectTrigger className="w-[170px] h-9" aria-label={t('escalations.escalatedBy')}>
            <SelectValue placeholder={t('escalations.escalatedBy')} />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{t('escalations.escalatedBy')}: {tCommon('all')}</SelectItem>
            {facets?.escalators.map((a) => (
              <SelectItem key={a.value} value={a.value}>{a.label} ({a.count})</SelectItem>
            ))}
          </SelectContent>
        </Select>
        {nFilters > 0 && (
          <Button variant="ghost" size="sm" onClick={resetFilters}>
            <FilterX className="h-4 w-4 mr-1" />
            {t('escalations.clearFilters', { count: nFilters })}
          </Button>
        )}
        <Button ref={refreshBtnRef} variant="outline" size="sm" onClick={() => refetch()} aria-label={tCommon('refresh')}>
          <RefreshCw className={`h-4 w-4 ${isFetching ? 'animate-spin' : ''}`} />
        </Button>
      </div>

      {/* Bulk Action Bar */}
      {activeSelection.size > 0 && (
        <div className="flex items-center justify-between rounded-md border border-primary/50 bg-primary/5 px-3 py-2">
          <span className="text-sm font-medium">
            {t('escalations.selected', { count: activeSelection.size })}
          </span>
          <div className="flex gap-2">
            <Button size="sm" variant="outline" onClick={() => { setBulkAction('resolve'); setBulkNotes(''); setIsBulkDialogOpen(true); }}>
              <CheckCircle className="h-4 w-4 mr-1" />
              {t('escalations.bulkResolve')}
            </Button>
            <Button size="sm" variant="outline" className="text-success hover:bg-success-subtle" onClick={() => { setBulkAction('approve'); setBulkNotes(''); setIsBulkDialogOpen(true); }}>
              <ThumbsUp className="h-4 w-4 mr-1" />
              {t('escalations.bulkApprove')}
            </Button>
            <Button size="sm" variant="outline" className="text-destructive hover:bg-destructive-subtle" onClick={() => { setBulkAction('reject'); setBulkNotes(''); setIsBulkDialogOpen(true); }}>
              <XCircle className="h-4 w-4 mr-1" />
              {t('escalations.bulkReject')}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setSelectedIds(new Set())}>
              {tCommon('cancel')}
            </Button>
          </div>
        </div>
      )}

      {/* Split view: list (scrolls inside) + detail */}
      <div className="grid flex-1 min-h-0 gap-3 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
        <Card className="flex min-h-0 flex-col">
          <div className="flex-1 overflow-auto">
            <Table>
              <TableHeader className="sticky top-0 bg-background z-10">
                <TableRow>
                  <TableHead className="w-10">
                    <Checkbox
                      checked={selectableIds.length > 0 && activeSelection.size === selectableIds.length}
                      disabled={selectableIds.length === 0}
                      onCheckedChange={toggleSelectAll}
                      aria-label={t('escalations.selectAll')}
                    />
                  </TableHead>
                  <TableHead>{t('escalations.reference')}</TableHead>
                  <TableHead>{t('escalations.escalatedBy')}</TableHead>
                  <TableHead>{t('escalations.slaColumn')}</TableHead>
                  <TableHead>{t('escalations.priority')}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filteredEscalations?.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={5} className="text-center py-8 text-muted-foreground">
                      <CheckCircle className="h-8 w-8 mx-auto mb-2 text-success" />
                      {nFilters > 0 ? t('escalations.noMatch') : t('escalations.noPending')}
                    </TableCell>
                  </TableRow>
                ) : (
                  filteredEscalations?.map((esc) => {
                    const priorityLevel = getPriorityLevel(esc.priority_score);
                    const canHandle = canHandleEscalation(esc);
                    const isSelected = selected?.queue_id === esc.queue_id;
                    return (
                      <TableRow
                        key={esc.queue_id}
                        className={`cursor-pointer ${isSelected ? 'bg-muted' : 'hover:bg-muted/50'}`}
                        onClick={() => setSelectedEscalation(esc)}
                        aria-selected={isSelected}
                      >
                        <TableCell onClick={(e) => e.stopPropagation()}>
                          <Checkbox
                            checked={canHandle && activeSelection.has(esc.queue_id)}
                            disabled={!canHandle}
                            onCheckedChange={() => toggleSelect(esc.queue_id)}
                            aria-label={t('escalations.selectRow', { reference: esc.case_reference || esc.queue_id })}
                          />
                        </TableCell>
                        <TableCell>
                          <p className="font-medium">{esc.case_reference || '—'}</p>
                          <p className="text-xs text-muted-foreground">
                            {t('workflowNames.' + esc.case_type)}
                            {esc.location_name ? ` · ${esc.location_name}` : ''}
                          </p>
                        </TableCell>
                        <TableCell>
                          <p className="text-sm">{esc.escalated_by_name}</p>
                          <p className="text-xs text-muted-foreground flex items-center gap-1">
                            <Clock className="h-3 w-3" />
                            {formatDistanceToNow(new Date(esc.escalated_at), { addSuffix: true, locale: dateLocale })}
                          </p>
                        </TableCell>
                        <TableCell>{slaLabel(esc)}</TableCell>
                        <TableCell>
                          <Badge className={PRIORITY_COLORS[priorityLevel]}>
                            {t(`escalations.${priorityLevel}`)}
                          </Badge>
                          {!canHandle && (
                            <Badge variant="outline" className="ml-1" title={t('escalations.ownEscalationHint')}>
                              {t('escalations.ownEscalation')}
                            </Badge>
                          )}
                        </TableCell>
                      </TableRow>
                    );
                  })
                )}
              </TableBody>
            </Table>
          </div>
          {/* Pagination */}
          <div className="flex items-center justify-between border-t px-3 py-2 text-sm">
            <span className="text-muted-foreground">
              {t('escalations.pageInfo', { page, pages, total })}
            </span>
            <div className="flex gap-1">
              <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage((p) => p - 1)} aria-label={tCommon('previous')}>
                <ChevronLeft className="h-4 w-4" />
              </Button>
              <Button variant="outline" size="sm" disabled={page >= pages} onClick={() => setPage((p) => p + 1)} aria-label={tCommon('next')}>
                <ChevronRight className="h-4 w-4" />
              </Button>
            </div>
          </div>
        </Card>

        {/* Detail pane */}
        <Card className="flex min-h-0 flex-col overflow-auto">
          {!selected ? (
            <div className="flex flex-1 items-center justify-center p-6 text-muted-foreground">
              {t('escalations.selectToView')}
            </div>
          ) : (
            <div className="flex flex-1 flex-col gap-4 p-4">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <p className="text-lg font-semibold">{selected.case_reference || '—'}</p>
                  <p className="text-sm text-muted-foreground">{t('workflowNames.' + selected.case_type)}</p>
                </div>
                {slaLabel(selected)}
              </div>
              <div className="grid grid-cols-2 gap-3 text-sm">
                <div>
                  <Label className="text-muted-foreground">{t('escalations.escalatedBy')}</Label>
                  <p>{selected.escalated_by_name}</p>
                  <p className="text-xs text-muted-foreground">{selected.escalated_by_email}</p>
                </div>
                <div>
                  <Label className="text-muted-foreground">{t('escalations.escalatedAt')}</Label>
                  <p>{new Date(selected.escalated_at).toLocaleString(locale)}</p>
                </div>
                <div>
                  <Label className="text-muted-foreground">{t('escalations.site')}</Label>
                  <p>{selected.location_name || '—'}</p>
                </div>
                <div>
                  <Label className="text-muted-foreground">{t('escalations.priority')}</Label>
                  <div>
                    <Badge className={PRIORITY_COLORS[getPriorityLevel(selected.priority_score)]}>
                      {t(`escalations.${getPriorityLevel(selected.priority_score)}`)}
                    </Badge>
                  </div>
                </div>
                {selected.assigned_to_name && (
                  <div className="col-span-2">
                    <Label className="text-muted-foreground">{t('escalations.assignedTo')}</Label>
                    <p>{selected.assigned_to_name}</p>
                  </div>
                )}
              </div>
              <div>
                <Label className="text-muted-foreground">{t('escalations.reason')}</Label>
                <p className="mt-1 whitespace-pre-wrap rounded-md bg-muted p-3 text-sm">{selected.reason}</p>
              </div>
              <div className="mt-auto flex flex-wrap gap-2 border-t pt-3">
                {!canHandleSelected ? (
                  <p className="text-sm text-muted-foreground">{t('escalations.ownEscalationHint')}</p>
                ) : (<>
                  <Button className="bg-success text-success-foreground hover:bg-success/90" onClick={() => setIsApproveDialogOpen(true)}>
                    <ThumbsUp className="h-4 w-4 mr-2" />
                    {t('escalations.approve')}
                  </Button>
                  <Button variant="destructive" onClick={() => setIsRejectDialogOpen(true)}>
                    <XCircle className="h-4 w-4 mr-2" />
                    {t('escalations.reject')}
                  </Button>
                  <Button variant="outline" onClick={() => setIsResolveDialogOpen(true)}>
                    <CheckCircle className="h-4 w-4 mr-2" />
                    {t('escalations.resolve')}
                  </Button>
                  <Button variant="outline" onClick={() => setIsReassignDialogOpen(true)}>
                    <UserCheck className="h-4 w-4 mr-2" />
                    {t('escalations.reassign')}
                  </Button>
                </>)}
              </div>
            </div>
          )}
        </Card>
      </div>

      {/* Resolve Dialog */}
      <Dialog open={isResolveDialogOpen} onOpenChange={(open) => {
        setIsResolveDialogOpen(open);
        if (!open) {
          setResolutionNotes('');
          restoreFocus();
        }
      }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('escalations.resolve')}</DialogTitle>
            <DialogDescription>
              {t('escalations.resolveDescription', { reference: selectedEscalation?.case_reference || selectedEscalation?.id || '' })}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div>
              <Label>{t('escalations.resolutionNotes')} *</Label>
              <Textarea
                value={resolutionNotes}
                onChange={(e) => setResolutionNotes(e.target.value)}
                placeholder={t('escalations.resolutionNotesPlaceholder')}
                rows={4}
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setIsResolveDialogOpen(false)}>
              {tCommon('cancel')}
            </Button>
            <Button
              onClick={() => selectedEscalation && resolveMutation.mutate({ queueId: selectedEscalation.queue_id, notes: resolutionNotes })}
              disabled={resolveMutation.isPending || resolutionNotes.trim().length < 5}
            >
              {resolveMutation.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {t('escalations.resolve')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Approve Dialog */}
      <Dialog open={isApproveDialogOpen} onOpenChange={(open) => {
        setIsApproveDialogOpen(open);
        if (!open) {
          setApproveNotes('');
          restoreFocus();
        }
      }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <ThumbsUp className="h-5 w-5 text-success" />
              {t('escalations.approveTitle')}
            </DialogTitle>
            <DialogDescription>
              {t('escalations.approveDescription', { reference: selectedEscalation?.case_reference || '' })}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="p-3 bg-muted rounded-md">
              <p className="text-sm font-medium">{t('escalations.reason')}</p>
              <p className="text-sm text-muted-foreground mt-1">{selectedEscalation?.reason}</p>
            </div>
            <div>
              <Label>{t('escalations.approveNotes')}</Label>
              <Textarea
                value={approveNotes}
                onChange={(e) => setApproveNotes(e.target.value)}
                placeholder={t('escalations.approveNotesPlaceholder')}
                rows={3}
              />
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setIsApproveDialogOpen(false)}>
              {tCommon('cancel')}
            </Button>
            <Button
              className="bg-success text-success-foreground hover:bg-success/90"
              onClick={() => selectedEscalation && approveMutation.mutate({
                queueId: selectedEscalation.queue_id,
                notes: approveNotes,
              })}
              disabled={approveMutation.isPending}
            >
              {approveMutation.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {t('escalations.confirmApprove')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Reject Dialog */}
      <Dialog open={isRejectDialogOpen} onOpenChange={(open) => {
        setIsRejectDialogOpen(open);
        if (!open) {
          setRejectionReason('');
          restoreFocus();
        }
      }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <XCircle className="h-5 w-5 text-destructive" />
              {t('escalations.rejectTitle')}
            </DialogTitle>
            <DialogDescription>
              {t('escalations.rejectDescription', { reference: selectedEscalation?.case_reference || '' })}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="p-3 bg-muted rounded-md">
              <p className="text-sm font-medium">{t('escalations.reason')}</p>
              <p className="text-sm text-muted-foreground mt-1">{selectedEscalation?.reason}</p>
            </div>
            <div>
              <Label>{t('escalations.rejectionReason')} *</Label>
              <Textarea
                value={rejectionReason}
                onChange={(e) => setRejectionReason(e.target.value)}
                placeholder={t('escalations.rejectionReasonPlaceholder')}
                rows={4}
              />
              <p className="text-xs text-muted-foreground mt-1">
                {rejectionReason.length}/500 ({t('escalations.rejectionMinChars')})
              </p>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setIsRejectDialogOpen(false)}>
              {tCommon('cancel')}
            </Button>
            <Button
              variant="destructive"
              onClick={() => selectedEscalation && rejectMutation.mutate({
                queueId: selectedEscalation.queue_id,
                reason: rejectionReason,
              })}
              disabled={rejectMutation.isPending || rejectionReason.trim().length < 5}
            >
              {rejectMutation.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {t('escalations.confirmReject')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Assign Dialog */}
      <Dialog open={isReassignDialogOpen} onOpenChange={(open) => {
        setIsReassignDialogOpen(open);
        if (!open) {
          setSelectedAgentId('');
          restoreFocus();
        }
      }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('escalations.reassign')}</DialogTitle>
            <DialogDescription>
              {t('escalations.reassignDescription', { reference: selectedEscalation?.case_reference || selectedEscalation?.id || '' })}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div>
              <Label>{t('escalations.selectAgent')}</Label>
              <Select value={selectedAgentId} onValueChange={setSelectedAgentId}>
                <SelectTrigger>
                  <SelectValue placeholder={t('escalations.selectAgentPlaceholder')} />
                </SelectTrigger>
                <SelectContent>
                  {agents?.map((agent) => (
                    <SelectItem key={agent.agent_profile_id} value={agent.agent_profile_id}>
                      {agent.agent_name} ({agent.capacity_percentage.toFixed(0)}%) - {t('workloadStatus.' + agent.workload_status)}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setIsReassignDialogOpen(false)}>
              {tCommon('cancel')}
            </Button>
            <Button
              onClick={() => selectedEscalation && assignMutation.mutate({ queueId: selectedEscalation.queue_id, agentId: selectedAgentId })}
              disabled={assignMutation.isPending || !selectedAgentId}
            >
              {assignMutation.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {t('escalations.reassign')}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Bulk Action Confirm Dialog */}
      <Dialog open={isBulkDialogOpen} onOpenChange={(open) => {
        setIsBulkDialogOpen(open);
        if (!open) {
          setBulkNotes('');
          restoreFocus();
        }
      }}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t('escalations.bulkConfirm')}</DialogTitle>
            <DialogDescription>
              {t('escalations.bulkConfirmDescription', { count: activeSelection.size })}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            {(bulkAction === 'resolve' || bulkAction === 'reject') && (
              <div>
                <Label>
                  {bulkAction === 'resolve' ? t('escalations.resolutionNotes') : t('escalations.rejectionReason')} *
                </Label>
                <Textarea
                  value={bulkNotes}
                  onChange={(e) => setBulkNotes(e.target.value)}
                  placeholder={bulkAction === 'resolve' ? t('escalations.resolutionNotesPlaceholder') : t('escalations.rejectionReasonPlaceholder')}
                  rows={4}
                />
              </div>
            )}
            {bulkAction === 'approve' && (
              <div>
                <Label>{t('escalations.approveNotes')}</Label>
                <Textarea
                  value={bulkNotes}
                  onChange={(e) => setBulkNotes(e.target.value)}
                  placeholder={t('escalations.approveNotesPlaceholder')}
                  rows={3}
                />
              </div>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setIsBulkDialogOpen(false)}>
              {tCommon('cancel')}
            </Button>
            <Button
              onClick={() => bulkAction && bulkMutation.mutate({
                action: bulkAction,
                ids: Array.from(activeSelection),
                notes: bulkNotes,
              })}
              disabled={
                bulkMutation.isPending ||
                ((bulkAction === 'resolve' || bulkAction === 'reject') && bulkNotes.trim().length < 5)
              }
              variant={bulkAction === 'reject' ? 'destructive' : bulkAction === 'approve' ? 'default' : 'default'}
              className={bulkAction === 'approve' ? 'bg-success text-success-foreground hover:bg-success/90' : ''}
            >
              {bulkMutation.isPending && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {bulkAction && t(`escalations.bulk${bulkAction.charAt(0).toUpperCase() + bulkAction.slice(1)}`)}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
