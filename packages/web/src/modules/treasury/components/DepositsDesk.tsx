/**
 * Bank deposits desk (F4): KPI band, the booked cash still to deposit
 * grouped by entity (one deposit = one entity) with "prepare", the deposits
 * by status and the detail panel. No page scroll: each panel scrolls inside.
 *
 * Treasury (view_all / reconcile) sees every entity; a preparer sees only
 * its entity — the API scopes, the UI only follows the permission hints and
 * per-deposit `permissions`.
 */

'use client';

import { useMemo, useState } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import { AlertTriangle, Loader2, Plus, RefreshCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { cn } from '@/core/utils';
import { useDebouncedValue } from '../hooks/useReversements';
import { useDepositSummary, useDeposits, useEligibleSessions, useHasPermission } from '../hooks/useBank';
import type { DepositStatus } from '../types/bank';
import { DEPOSIT_STATUSES, SEARCH_MAX, groupSessionsByEntity, liveDepositCount, type EntitySessions } from '../utils/bank';
import { formatDate, formatDateTime, formatMoney } from '../utils/reversement';
import { DepositStatusBadge } from './BankBadges';
import { DepositPrepareDialog } from './DepositPrepareDialog';
import { DepositSheet } from './DepositSheet';
import { CashLoadError } from './CashLoadError';

const PAGE_SIZE = 25;
type StatusFilter = DepositStatus | 'all';
const FILTERS: readonly StatusFilter[] = ['all', ...DEPOSIT_STATUSES];

function Spinner() {
  const t = useTranslations('treasury.bank');
  return (
    <div className="flex h-full items-center justify-center p-4">
      <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
    </div>
  );
}

export function Kpi({ label, value, tone }: { label: string; value: string; tone?: 'warning' | 'danger' | 'info' }) {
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
      <p className="truncate text-lg font-semibold tabular-nums">{value}</p>
    </div>
  );
}

function KpiStrip() {
  const t = useTranslations('treasury.deposits');
  const locale = useLocale();
  const { data, isLoading, error } = useDepositSummary();
  const show = (v: string | undefined) => (isLoading ? '…' : error || v == null ? '—' : v);
  const toDeposit = data?.to_deposit;
  const transit = data?.by_status.in_transit;
  const discrepancy = data?.by_status.discrepancy.count;
  return (
    <div className="grid shrink-0 grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-5" aria-label={t('kpi.title')}>
      <Kpi
        label={t('kpi.toDeposit', { n: toDeposit?.sessions ?? 0 })}
        value={show(toDeposit ? formatMoney(toDeposit.amount, locale) : undefined)}
        tone={toDeposit?.sessions ? 'warning' : undefined}
      />
      <Kpi label={t('kpi.live')} value={show(data ? String(liveDepositCount(data)) : undefined)} />
      <Kpi
        label={t('kpi.inTransit', { n: transit?.count ?? 0 })}
        value={show(transit ? formatMoney(transit.amount, locale) : undefined)}
        tone={transit?.count ? 'info' : undefined}
      />
      <Kpi label={t('kpi.discrepancy')} value={show(discrepancy == null ? undefined : String(discrepancy))} tone={discrepancy ? 'danger' : undefined} />
      <Kpi label={t('kpi.confirmed')} value={show(data ? formatMoney(data.by_status.confirmed.amount, locale) : undefined)} />
    </div>
  );
}

export function EligiblePanel({
  groups,
  canPrepare,
  isLoading,
  error,
  onRetry,
  onPrepare,
}: {
  groups: EntitySessions[];
  canPrepare: boolean;
  isLoading: boolean;
  error: unknown;
  onRetry: () => void;
  onPrepare: (group: EntitySessions) => void;
}) {
  const t = useTranslations('treasury.deposits');
  const locale = useLocale();
  return (
    <section className="flex min-h-0 flex-col rounded-lg border">
      <header className="border-b px-3 py-2">
        <h2 className="text-sm font-semibold">{t('eligible.title')}</h2>
        <p className="text-[11px] text-muted-foreground">{t('eligible.subtitle')}</p>
      </header>
      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <Spinner />
        ) : error ? (
          <CashLoadError error={error} onRetry={onRetry} />
        ) : groups.length === 0 ? (
          <p className="p-4 text-center text-xs text-muted-foreground">{t('eligible.empty')}</p>
        ) : (
          <ul>
            {groups.map((g) => {
              const notCounted = g.sessions.filter((s) => s.is_historical || !s.counted).length;
              const oldest = g.sessions.reduce<string | null>(
                (min, s) => (s.business_date && (!min || s.business_date < min) ? s.business_date : min),
                null,
              );
              return (
                <li key={g.entity_code} className="space-y-1 border-b px-3 py-2 text-xs" data-testid={`eligible-${g.entity_code}`}>
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0">
                      <p className="truncate font-medium">{g.entity_code}</p>
                      <p className="text-[11px] text-muted-foreground">
                        {t('eligible.detail', { n: g.sessions.length, oldest: formatDate(oldest, locale) })}
                      </p>
                    </div>
                    <span className="whitespace-nowrap font-semibold tabular-nums">{formatMoney(g.amount, locale)}</span>
                  </div>
                  {notCounted > 0 && (
                    <p className="flex items-center gap-1 text-[11px] text-warning-subtle-foreground">
                      <AlertTriangle className="h-3 w-3" aria-hidden /> {t('eligible.notCounted', { n: notCounted })}
                    </p>
                  )}
                  {canPrepare && (
                    <Button size="sm" variant="outline" onClick={() => onPrepare(g)}>
                      <Plus className="mr-1 h-4 w-4" aria-hidden /> {t('eligible.prepare')}
                    </Button>
                  )}
                </li>
              );
            })}
          </ul>
        )}
      </div>
    </section>
  );
}

function DepositsPanel({ onOpen }: { onOpen: (id: string) => void }) {
  const t = useTranslations('treasury.deposits');
  const tb = useTranslations('treasury.bank');
  const locale = useLocale();
  const [filter, setFilter] = useState<StatusFilter>('all');
  const [search, setSearch] = useState('');
  const q = useDebouncedValue(search.trim(), 300);
  // Any filter change goes back to the first page in the same render.
  const signature = `${filter}|${q}`;
  const [paging, setPaging] = useState({ signature, page: 1 });
  const page = paging.signature === signature ? paging.page : 1;
  const setPage = (next: (p: number) => number) => setPaging({ signature, page: next(page) });
  const { data, isLoading, error, refetch } = useDeposits({ status: filter === 'all' ? null : filter, q }, page, PAGE_SIZE);
  const items = data?.items ?? [];
  const pages = data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : 1;
  return (
    <section className="flex min-h-0 flex-col rounded-lg border">
      <header className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-2">
        <h2 className="text-sm font-semibold">{t('list.title', { n: data?.total ?? 0 })}</h2>
        <div className="inline-flex flex-wrap rounded-md border p-0.5" role="group" aria-label={t('list.filter')}>
          {FILTERS.map((f) => (
            <button
              key={f}
              type="button"
              aria-pressed={filter === f}
              onClick={() => setFilter(f)}
              className={`rounded px-2 py-1 text-[11px] ${filter === f ? 'bg-primary text-primary-foreground' : 'text-muted-foreground'}`}
            >
              {f === 'all' ? t('list.all') : t(`status.${f}`)}
            </button>
          ))}
        </div>
        <Input
          type="search"
          value={search}
          maxLength={SEARCH_MAX}
          onChange={(e) => setSearch(e.target.value)}
          placeholder={t('list.searchPlaceholder')}
          aria-label={t('list.search')}
          className="h-9 w-full text-xs"
        />
      </header>
      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <Spinner />
        ) : error ? (
          <CashLoadError error={error} onRetry={() => refetch()} />
        ) : items.length === 0 ? (
          <p className="p-4 text-center text-xs text-muted-foreground">{t('list.empty')}</p>
        ) : (
          <table className="w-full text-xs">
            <thead className="sticky top-0 bg-muted text-left">
              <tr>
                <th className="px-3 py-1.5 font-medium">{t('list.reference')}</th>
                <th className="px-3 py-1.5 font-medium">{t('list.entity')}</th>
                <th className="px-3 py-1.5 font-medium">{t('list.slip')}</th>
                <th className="px-3 py-1.5 font-medium">{t('list.status')}</th>
                <th className="px-3 py-1.5 text-right font-medium">{t('list.amount')}</th>
              </tr>
            </thead>
            <tbody>
              {items.map((d) => (
                <tr
                  key={d.id}
                  tabIndex={0}
                  role="button"
                  aria-label={t('list.open', { reference: d.reference })}
                  onClick={() => onOpen(d.id)}
                  onKeyDown={(e) => {
                    if (e.key === 'Enter' || e.key === ' ') {
                      e.preventDefault();
                      onOpen(d.id);
                    }
                  }}
                  className="cursor-pointer border-t hover:bg-muted focus:bg-muted focus:outline-none"
                >
                  <td className="px-3 py-2">
                    <span className="font-medium">{d.reference}</span>
                    <span className="block text-[11px] text-muted-foreground">
                      {formatDateTime(d.prepared_at, locale)} · {t('list.sessions', { n: d.sessions_count })}
                    </span>
                  </td>
                  <td className="px-3 py-2">
                    {d.entity_name}
                    {d.bank_code && <span className="block text-[11px] text-muted-foreground">{d.bank_code}</span>}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2">
                    {d.slip_number ? `${d.slip_number} · ${formatDate(d.slip_date, locale)}` : '—'}
                  </td>
                  <td className="px-3 py-2">
                    <span className="inline-flex items-center gap-1">
                      <DepositStatusBadge status={d.status} />
                      {d.account_is_mock && (
                        <AlertTriangle className="h-3.5 w-3.5 text-destructive" aria-label={tb('account.mock')} />
                      )}
                    </span>
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                    {formatMoney(d.expected_amount, locale, d.currency)}
                    {d.confirmed_amount != null && d.confirmed_amount !== d.expected_amount && (
                      <span className="block text-[11px] text-destructive">{formatMoney(d.confirmed_amount, locale, d.currency)}</span>
                    )}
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
            {tb('common.previous')}
          </Button>
          <span>{tb('common.page', { page, pages })}</span>
          <Button size="sm" variant="ghost" disabled={page >= pages} onClick={() => setPage((p) => p + 1)}>
            {tb('common.next')}
          </Button>
        </footer>
      )}
    </section>
  );
}

export function DepositsDesk() {
  const t = useTranslations('treasury.deposits');
  const tb = useTranslations('treasury.bank');
  const canPrepare = useHasPermission('treasury.prepare_deposit');
  const eligible = useEligibleSessions();
  const groups = useMemo(() => groupSessionsByEntity(eligible.data ?? []), [eligible.data]);
  const [preparing, setPreparing] = useState<EntitySessions | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);

  return (
    <div className="dashboard-full-bleed flex h-[calc(100vh-4rem)] flex-col gap-3 px-4 pb-4 pt-4 md:px-6">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold">{t('page.title')}</h1>
          <p className="text-xs text-muted-foreground">{t('page.subtitle')}</p>
        </div>
        <Button
          size="sm"
          variant="outline"
          onClick={() => eligible.refetch()}
          disabled={eligible.isFetching}
          aria-label={tb('common.refresh')}
        >
          <RefreshCw className={`h-4 w-4 ${eligible.isFetching ? 'animate-spin' : ''}`} aria-hidden />
        </Button>
      </header>
      <KpiStrip />
      <div className="grid min-h-0 flex-1 gap-3 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
        <EligiblePanel
          groups={groups}
          canPrepare={canPrepare}
          isLoading={eligible.isLoading}
          error={eligible.error}
          onRetry={() => eligible.refetch()}
          onPrepare={setPreparing}
        />
        <DepositsPanel onOpen={setOpenId} />
      </div>
      {preparing && (
        <DepositPrepareDialog
          key={preparing.entity_code}
          group={preparing}
          onClose={() => setPreparing(null)}
          onCreated={setOpenId}
        />
      )}
      <DepositSheet depositId={openId} onClose={() => setOpenId(null)} />
    </div>
  );
}
