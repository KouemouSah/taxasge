/**
 * Reversements desk (F3): KPI strip, what is owed per (debtor, beneficiary)
 * pair with "prepare a batch", the batches by status and the detail panel.
 * No page scroll: each panel scrolls inside itself.
 *
 * Treasury (prepare / approve) sees every batch; a supervisor of a
 * beneficiary entity sees only its own batches (read + confirm) — the API
 * filters, the UI only follows `can_prepare` and per-batch `permissions`.
 */

'use client';

import { useMemo, useState } from 'react';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { AlertTriangle, Loader2, Plus, RefreshCw, Settings2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { cn } from '@/core/utils';
import {
  useReversementBatches,
  useDebouncedValue,
  useReversementPolicies,
  useReversementSummary,
  useReversementPending,
} from '../hooks/useReversements';
import { useCanManageTreasurySettings } from '../hooks/useCollection';
import type { ReversementPendingItem, ReversementStatus } from '../types/reversement';
import {
  REVERSEMENT_STATUSES,
  SEARCH_MAX,
  beneficiaryOptions,
  formatDate,
  formatMoney,
  liveCount,
  type BeneficiaryOption,
} from '../utils/reversement';
import { ReversementBatchSheet } from './ReversementBatchSheet';
import { ReversementCreateDialog } from './ReversementCreateDialog';
import { ReversementStatusBadge } from './ReversementBadges';
import { CashLoadError } from './CashLoadError';

const PAGE_SIZE = 25;
type StatusFilter = ReversementStatus | 'all';
const FILTERS: readonly StatusFilter[] = ['all', ...REVERSEMENT_STATUSES];
const ALL = 'all';

function Spinner() {
  const t = useTranslations('treasury.reversements');
  return (
    <div className="flex h-full items-center justify-center p-4">
      <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
    </div>
  );
}

function Kpi({ label, value, tone }: { label: string; value: string; tone?: 'warning' | 'danger' | 'info' }) {
  return (
    <div
      className={cn(
        'rounded-lg border px-3 py-2',
        tone === 'warning' && 'bg-warning-subtle text-warning-subtle-foreground',
        tone === 'danger' && 'bg-destructive-subtle text-destructive-subtle-foreground',
        tone === 'info' && 'bg-info-subtle text-info-subtle-foreground',
      )}
    >
      <p className="truncate text-[11px] opacity-80">{label}</p>
      <p className="text-lg font-semibold tabular-nums">{value}</p>
    </div>
  );
}

function KpiStrip({ totalNet }: { totalNet: number | null }) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const { data, isLoading, error } = useReversementSummary();
  const n = (v: number | undefined) => (isLoading ? '…' : error || v == null ? '—' : String(v));
  const submitted = data?.by_status.submitted.count;
  const executed = data?.by_status.executed.count;
  return (
    <div className="grid shrink-0 grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5" aria-label={t('kpi.title')}>
      <Kpi label={t('kpi.owed')} value={totalNet == null ? '—' : formatMoney(totalNet, locale)} />
      <Kpi label={t('kpi.live')} value={n(data ? liveCount(data) : undefined)} />
      <Kpi label={t('kpi.toApprove')} value={n(submitted)} tone={submitted ? 'info' : undefined} />
      <Kpi label={t('kpi.overdue')} value={n(data?.overdue)} tone={data?.overdue ? 'danger' : undefined} />
      <Kpi label={t('kpi.toConfirm')} value={n(executed)} tone={executed ? 'warning' : undefined} />
    </div>
  );
}

function PendingPanel({
  items,
  canPrepare,
  isLoading,
  error,
  onRetry,
  onCreate,
}: {
  items: ReversementPendingItem[];
  canPrepare: boolean;
  isLoading: boolean;
  error: unknown;
  onRetry: () => void;
  onCreate: (pair: ReversementPendingItem) => void;
}) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  return (
    <section className="flex min-h-0 flex-col rounded-lg border">
      <header className="border-b px-3 py-2">
        <h2 className="text-sm font-semibold">{t('pending.title')}</h2>
        <p className="text-[11px] text-muted-foreground">{t('pending.subtitle')}</p>
      </header>
      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <Spinner />
        ) : error ? (
          <CashLoadError error={error} onRetry={onRetry} />
        ) : items.length === 0 ? (
          <p className="p-4 text-center text-xs text-muted-foreground">{t('pending.empty')}</p>
        ) : (
          <ul>
            {items.map((p) => (
              <li key={`${p.debtor_entity_code}-${p.beneficiary_entity_code}`} className="space-y-1 border-b px-3 py-2 text-xs">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <p className="truncate font-medium">{p.beneficiary_name}</p>
                    <p className="text-[11px] text-muted-foreground">
                      {t('pending.pair', { debtor: p.debtor_entity_code, beneficiary: p.beneficiary_entity_code })}
                    </p>
                  </div>
                  <span className="whitespace-nowrap font-semibold tabular-nums">{formatMoney(p.net, locale)}</span>
                </div>
                <p className="text-[11px] text-muted-foreground">
                  {t('pending.detail', { shares: p.shares, oldest: formatDate(p.oldest_held_at, locale) })}
                  {p.reversals > 0 &&
                    ` · ${t('pending.reversals', { n: p.reversals, amount: formatMoney(p.reversal_amount, locale) })}`}
                  {p.live_batches > 0 && ` · ${t('pending.live', { n: p.live_batches })}`}
                </p>
                {!p.has_account && (
                  <p className="flex items-center gap-1 text-[11px] text-destructive">
                    <AlertTriangle className="h-3 w-3" aria-hidden /> {t('pending.noAccount')}
                  </p>
                )}
                {canPrepare && (
                  <Button size="sm" variant="outline" disabled={p.net <= 0} onClick={() => onCreate(p)}>
                    <Plus className="mr-1 h-4 w-4" aria-hidden /> {t('pending.create')}
                  </Button>
                )}
              </li>
            ))}
          </ul>
        )}
      </div>
    </section>
  );
}

function BatchesPanel({
  onOpen,
  beneficiaries,
}: {
  onOpen: (id: string) => void;
  beneficiaries: BeneficiaryOption[];
}) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const [filter, setFilter] = useState<StatusFilter>('all');
  const [beneficiary, setBeneficiary] = useState<string>(ALL);
  const [search, setSearch] = useState('');
  const q = useDebouncedValue(search.trim(), 300);
  // Any filter change goes back to the first page (offset 0) in the same render.
  const signature = `${filter}|${beneficiary}|${q}`;
  const [paging, setPaging] = useState({ signature, page: 1 });
  const page = paging.signature === signature ? paging.page : 1;
  const setPage = (next: (p: number) => number) => setPaging({ signature, page: next(page) });
  const { data, isLoading, error, refetch } = useReversementBatches(
    { status: filter === 'all' ? null : filter, beneficiary: beneficiary === ALL ? null : beneficiary, q },
    page,
    PAGE_SIZE,
  );
  const items = data?.items ?? [];
  const pages = data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : 1;
  return (
    <section className="flex min-h-0 flex-col rounded-lg border">
      <header className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-2">
        <h2 className="text-sm font-semibold">{t('batches.title', { n: data?.total ?? 0 })}</h2>
        <div className="inline-flex flex-wrap rounded-md border p-0.5" role="group" aria-label={t('batches.filter')}>
          {FILTERS.map((f) => (
            <button
              key={f}
              type="button"
              aria-pressed={filter === f}
              onClick={() => {
                setFilter(f);
              }}
              className={`rounded px-2 py-1 text-[11px] ${filter === f ? 'bg-primary text-primary-foreground' : 'text-muted-foreground'}`}
            >
              {f === 'all' ? t('batches.all') : t(`status.${f}`)}
            </button>
          ))}
        </div>
        <div className="flex w-full flex-wrap gap-2">
          <Input
            type="search"
            value={search}
            maxLength={SEARCH_MAX}
            onChange={(e) => setSearch(e.target.value)}
            placeholder={t('batches.searchPlaceholder')}
            aria-label={t('batches.search')}
            className="h-9 min-w-0 flex-1 text-xs"
          />
          {beneficiaries.length > 1 && (
            <Select
              value={beneficiary}
              onValueChange={(v) => {
                setBeneficiary(v);
              }}
            >
              <SelectTrigger className="h-9 w-48 text-xs" aria-label={t('batches.beneficiaryFilter')}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value={ALL}>{t('batches.allBeneficiaries')}</SelectItem>
                {beneficiaries.map((b) => (
                  <SelectItem key={b.code} value={b.code}>
                    {b.name}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          )}
        </div>
      </header>
      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <Spinner />
        ) : error ? (
          <CashLoadError error={error} onRetry={() => refetch()} />
        ) : items.length === 0 ? (
          <p className="p-4 text-center text-xs text-muted-foreground">{t('batches.empty')}</p>
        ) : (
          <table className="w-full text-xs">
            <thead className="sticky top-0 bg-muted text-left">
              <tr>
                <th className="px-3 py-1.5 font-medium">{t('batches.reference')}</th>
                <th className="px-3 py-1.5 font-medium">{t('batches.beneficiary')}</th>
                <th className="px-3 py-1.5 font-medium">{t('batches.period')}</th>
                <th className="px-3 py-1.5 font-medium">{t('batches.status')}</th>
                <th className="px-3 py-1.5 text-right font-medium">{t('batches.amount')}</th>
              </tr>
            </thead>
            <tbody>
              {items.map((b) => (
                <tr
                  key={b.id}
                  tabIndex={0}
                  role="button"
                  aria-label={t('batches.open', { reference: b.reference })}
                  onClick={() => onOpen(b.id)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      onOpen(b.id);
                    }
                  }}
                  className="cursor-pointer border-t hover:bg-muted focus:bg-muted focus:outline-none"
                >
                  <td className="px-3 py-2">
                    <span className="font-medium">{b.reference}</span>
                    {b.origin === 'auto' && (
                      <span className="ml-1 rounded bg-muted px-1 text-[10px] text-muted-foreground">{t('origin.auto')}</span>
                    )}
                  </td>
                  <td className="px-3 py-2">{b.beneficiary_name}</td>
                  <td className="whitespace-nowrap px-3 py-2">
                    {formatDate(b.period_start, locale)} – {formatDate(b.period_end, locale)}
                  </td>
                  <td className="px-3 py-2">
                    <span className="inline-flex items-center gap-1">
                      <ReversementStatusBadge status={b.status} />
                      {b.overdue && <AlertTriangle className="h-3.5 w-3.5 text-destructive" aria-label={t('batches.overdue')} />}
                    </span>
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                    {formatMoney(b.total_amount, locale, b.currency)}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
      {pages > 1 && (
        <footer className="flex items-center justify-between border-t px-3 py-1.5 text-[11px]">
          <Button size="sm" variant="ghost" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
            {t('common.previous')}
          </Button>
          <span>{t('common.page', { page, pages })}</span>
          <Button size="sm" variant="ghost" disabled={page >= pages} onClick={() => setPage((p) => p + 1)}>
            {t('common.next')}
          </Button>
        </footer>
      )}
    </section>
  );
}

export function ReversementsDesk() {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const canManageSettings = useCanManageTreasurySettings();
  const pending = useReversementPending();
  const [creating, setCreating] = useState<ReversementPendingItem | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);
  const policies = useReversementPolicies(canManageSettings);
  const beneficiaries = useMemo(
    () => beneficiaryOptions(policies.data, pending.data?.items),
    [policies.data, pending.data?.items],
  );
  const canPrepare = !!pending.data?.can_prepare;
  const canApprove = !!pending.data?.can_approve;

  return (
    <div className="dashboard-full-bleed flex h-[calc(100vh-4rem)] flex-col gap-3 px-4 pb-4 pt-4 md:px-6">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold">{t('page.title')}</h1>
          <p className="text-xs text-muted-foreground">
            {canPrepare || canApprove ? t('page.subtitle') : t('page.subtitleEntity')}
          </p>
        </div>
        <div className="flex items-center gap-2">
          {canManageSettings && (
            <Button asChild size="sm" variant="outline">
              <Link href={`/${locale}/dashboard/agent/treasury/settings/reversement-policies`}>
                <Settings2 className="mr-1 h-4 w-4" aria-hidden /> {t('page.policies')}
              </Link>
            </Button>
          )}
          <Button
          size="sm"
          variant="outline"
          onClick={() => pending.refetch()}
          disabled={pending.isFetching}
          aria-label={t('common.refresh')}
        >
          <RefreshCw className={`h-4 w-4 ${pending.isFetching ? 'animate-spin' : ''}`} aria-hidden />
          </Button>
        </div>
      </header>
      <KpiStrip totalNet={pending.data?.total_net ?? null} />
      <div className="grid min-h-0 flex-1 gap-3 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <PendingPanel
          items={pending.data?.items ?? []}
          canPrepare={canPrepare}
          isLoading={pending.isLoading}
          error={pending.error}
          onRetry={() => pending.refetch()}
          onCreate={setCreating}
        />
        <BatchesPanel onOpen={setOpenId} beneficiaries={beneficiaries} />
      </div>
      <ReversementCreateDialog
        key={creating ? `${creating.debtor_entity_code}-${creating.beneficiary_entity_code}` : 'none'}
        pair={creating}
        onClose={() => setCreating(null)}
        onCreated={setOpenId}
      />
      <ReversementBatchSheet batchId={openId} canApprove={canApprove} onClose={() => setOpenId(null)} />
    </div>
  );
}
