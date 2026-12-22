/**
 * Bank reconciliation desk (F4, treasury.reconcile): KPI band, the manual
 * queue of statement lines (filters + per-line action panel) and the
 * imported statements (with the import dialog when treasury.import_statement
 * is held — `summary.can_import`). No page scroll: panels scroll inside.
 */

'use client';

import { useState } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import { AlertTriangle, Loader2, RefreshCw, Upload } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { cn } from '@/core/utils';
import { useDebouncedValue } from '../hooks/useReversements';
import { useBankAccounts, useReconciliationSummary, useStatementLines, useStatements } from '../hooks/useBank';
import type { BankAccountRow, LineDirection, LineStatus, StatementLine } from '../types/bank';
import { LINE_DIRECTIONS, LINE_STATUSES, SEARCH_MAX, lineOverdue } from '../utils/bank';
import { formatDate, formatDateTime, formatMoney } from '../utils/reversement';
import { LineStatusBadge } from './BankBadges';
import { Kpi } from './DepositsDesk';
import { StatementImportDialog } from './StatementImportDialog';
import { StatementLinePanel } from './StatementLinePanel';
import { CashLoadError } from './CashLoadError';

const PAGE_SIZE = 25;
const ALL = 'all';
type StatusFilter = LineStatus | typeof ALL;
type DirectionFilter = LineDirection | typeof ALL;
const STATUS_FILTERS: readonly StatusFilter[] = [...LINE_STATUSES, ALL];
const DIRECTION_FILTERS: readonly DirectionFilter[] = [ALL, ...LINE_DIRECTIONS];

function Spinner() {
  const t = useTranslations('treasury.bank');
  return (
    <div className="flex h-full items-center justify-center p-4">
      <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
    </div>
  );
}

function Pager({ page, pages, onPage }: { page: number; pages: number; onPage: (p: number) => void }) {
  const t = useTranslations('treasury.bank');
  if (pages <= 1) return null;
  return (
    <footer className="flex items-center justify-between border-t px-3 py-1.5 text-[11px]">
      <Button size="sm" variant="ghost" disabled={page <= 1} onClick={() => onPage(page - 1)}>
        {t('common.previous')}
      </Button>
      <span>{t('common.page', { page, pages })}</span>
      <Button size="sm" variant="ghost" disabled={page >= pages} onClick={() => onPage(page + 1)}>
        {t('common.next')}
      </Button>
    </footer>
  );
}

function Segmented<T extends string>({
  label,
  value,
  options,
  render,
  onChange,
}: {
  label: string;
  value: T;
  options: readonly T[];
  render: (v: T) => string;
  onChange: (v: T) => void;
}) {
  return (
    <div className="inline-flex flex-wrap rounded-md border p-0.5" role="group" aria-label={label}>
      {options.map((o) => (
        <button
          key={o}
          type="button"
          aria-pressed={value === o}
          onClick={() => onChange(o)}
          className={`rounded px-2 py-1 text-[11px] ${value === o ? 'bg-primary text-primary-foreground' : 'text-muted-foreground'}`}
        >
          {render(o)}
        </button>
      ))}
    </div>
  );
}

function AccountFilter({ accounts, value, onChange }: { accounts: BankAccountRow[]; value: string; onChange: (v: string) => void }) {
  const t = useTranslations('treasury.bankReconciliation');
  if (accounts.length < 2) return null;
  return (
    <Select value={value} onValueChange={onChange}>
      <SelectTrigger className="h-9 w-56 text-xs" aria-label={t('filters.account')}>
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>{t('filters.allAccounts')}</SelectItem>
        {accounts.map((a) => (
          <SelectItem key={a.id} value={a.id}>
            {`${a.entity_code} · ${a.bank_code} · ${a.account_masked ?? '—'}`}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

function KpiStrip() {
  const t = useTranslations('treasury.bankReconciliation');
  const locale = useLocale();
  const { data, isLoading, error } = useReconciliationSummary();
  const show = (v: string | undefined) => (isLoading ? '…' : error || v == null ? '—' : v);
  return (
    <div className="grid shrink-0 grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6" aria-label={t('kpi.title')}>
      <Kpi label={t('kpi.unmatched')} value={show(data ? String(data.unmatched) : undefined)} tone={data?.unmatched ? 'warning' : undefined} />
      <Kpi
        label={t('kpi.overdue', { days: data?.max_days ?? 0 })}
        value={show(data ? String(data.overdue) : undefined)}
        tone={data?.overdue ? 'danger' : undefined}
      />
      <Kpi label={t('kpi.credits')} value={show(data ? formatMoney(data.unmatched_credits, locale) : undefined)} />
      <Kpi label={t('kpi.debits')} value={show(data ? formatMoney(data.unmatched_debits, locale) : undefined)} />
      <Kpi label={t('kpi.disputed')} value={show(data ? String(data.disputed) : undefined)} tone={data?.disputed ? 'danger' : undefined} />
      <Kpi
        label={t('kpi.deposits')}
        value={show(data ? `${data.deposits_in_transit} / ${data.deposits_discrepancy}` : undefined)}
        tone={data?.deposits_discrepancy ? 'danger' : data?.deposits_in_transit ? 'info' : undefined}
      />
    </div>
  );
}

function LinesTable({
  items,
  maxDays,
  selectedId,
  onSelect,
}: {
  items: StatementLine[];
  maxDays: number | null;
  selectedId: string | null;
  onSelect: (line: StatementLine) => void;
}) {
  const t = useTranslations('treasury.bankReconciliation');
  const locale = useLocale();
  return (
    <table className="w-full text-xs">
      <thead className="sticky top-0 bg-muted text-left">
        <tr>
          <th className="px-3 py-1.5 font-medium">{t('lines.valueDate')}</th>
          <th className="px-3 py-1.5 font-medium">{t('lines.account')}</th>
          <th className="px-3 py-1.5 font-medium">{t('lines.description')}</th>
          <th className="px-3 py-1.5 font-medium">{t('lines.status')}</th>
          <th className="px-3 py-1.5 text-right font-medium">{t('lines.amount')}</th>
        </tr>
      </thead>
      <tbody>
        {items.map((l) => (
          <tr
            key={l.id}
            tabIndex={0}
            role="button"
            aria-pressed={selectedId === l.id}
            aria-label={t('lines.open', { date: formatDate(l.value_date, locale), amount: formatMoney(l.amount, locale, l.currency) })}
            onClick={() => onSelect(l)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' || e.key === ' ') {
                e.preventDefault();
                onSelect(l);
              }
            }}
            className={cn('cursor-pointer border-t hover:bg-muted focus:bg-muted focus:outline-none', selectedId === l.id && 'bg-muted')}
          >
            <td className="whitespace-nowrap px-3 py-2">
              {formatDate(l.value_date, locale)}
              <span className="flex items-center gap-1 text-[11px] text-muted-foreground">
                {t('lines.age', { n: l.age_days })}
                {maxDays != null && lineOverdue(l, maxDays) && <AlertTriangle className="h-3 w-3 text-destructive" aria-label={t('lines.overdue')} />}
              </span>
            </td>
            <td className="whitespace-nowrap px-3 py-2">
              {l.bank_code}
              <span className="block text-[11px] text-muted-foreground">{l.entity_code}</span>
            </td>
            <td className="max-w-[16rem] px-3 py-2">
              <span className="block truncate">{l.description || '—'}</span>
              <span className="block truncate text-[11px] text-muted-foreground">
                {[l.bank_reference, l.customer_reference].filter(Boolean).join(' · ') || '—'}
              </span>
            </td>
            <td className="px-3 py-2">
              <LineStatusBadge status={l.match_status} />
            </td>
            <td className={cn('whitespace-nowrap px-3 py-2 text-right tabular-nums', l.amount < 0 && 'text-destructive')}>
              {formatMoney(l.amount, locale, l.currency)}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function QueueTab({ accounts, maxDays }: { accounts: BankAccountRow[]; maxDays: number | null }) {
  const t = useTranslations('treasury.bankReconciliation');
  const [status, setStatus] = useState<StatusFilter>('unmatched');
  const [direction, setDirection] = useState<DirectionFilter>(ALL);
  const [account, setAccount] = useState<string>(ALL);
  const [search, setSearch] = useState('');
  const [selected, setSelected] = useState<StatementLine | null>(null);
  const q = useDebouncedValue(search.trim(), 300);
  const signature = `${status}|${direction}|${account}|${q}`;
  const [paging, setPaging] = useState({ signature, page: 1 });
  const page = paging.signature === signature ? paging.page : 1;
  const { data, isLoading, error, refetch } = useStatementLines(
    {
      status: status === ALL ? null : status,
      direction: direction === ALL ? null : direction,
      account_id: account === ALL ? null : account,
      q,
    },
    page,
    PAGE_SIZE,
  );
  const items = data?.items ?? [];
  const pages = data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : 1;

  return (
    <div className="grid h-full min-h-0 gap-3 lg:grid-cols-[minmax(0,3fr)_minmax(0,2fr)]">
      <section className="flex min-h-0 flex-col rounded-lg border">
        <header className="flex flex-wrap items-center gap-2 border-b px-3 py-2">
          <h2 className="mr-auto text-sm font-semibold">{t('lines.title', { n: data?.total ?? 0 })}</h2>
          <Segmented
            label={t('filters.status')}
            value={status}
            options={STATUS_FILTERS}
            render={(v) => (v === ALL ? t('filters.all') : t(`lineStatus.${v}`))}
            onChange={setStatus}
          />
          <Segmented
            label={t('filters.direction')}
            value={direction}
            options={DIRECTION_FILTERS}
            render={(v) => (v === ALL ? t('filters.allDirections') : t(`direction.${v}`))}
            onChange={setDirection}
          />
          <div className="flex w-full flex-wrap gap-2">
            <Input
              type="search"
              value={search}
              maxLength={SEARCH_MAX}
              onChange={(e) => setSearch(e.target.value)}
              placeholder={t('filters.searchPlaceholder')}
              aria-label={t('filters.search')}
              className="h-9 min-w-0 flex-1 text-xs"
            />
            <AccountFilter accounts={accounts} value={account} onChange={setAccount} />
          </div>
        </header>
        <div className="min-h-0 flex-1 overflow-auto">
          {isLoading ? (
            <Spinner />
          ) : error ? (
            <CashLoadError error={error} onRetry={() => refetch()} />
          ) : items.length === 0 ? (
            <p className="p-4 text-center text-xs text-muted-foreground">{t('lines.empty')}</p>
          ) : (
            <LinesTable items={items} maxDays={maxDays} selectedId={selected?.id ?? null} onSelect={setSelected} />
          )}
        </div>
        <Pager page={page} pages={pages} onPage={(p) => setPaging({ signature, page: p })} />
      </section>
      <section className="flex min-h-0 flex-col rounded-lg border" aria-label={t('panel.title')}>
        {selected ? (
          <StatementLinePanel key={selected.id} line={selected} onDone={() => setSelected(null)} />
        ) : (
          <p className="m-auto p-4 text-center text-xs text-muted-foreground">{t('panel.select')}</p>
        )}
      </section>
    </div>
  );
}

function StatementsTab({ accounts }: { accounts: BankAccountRow[] }) {
  const t = useTranslations('treasury.bankReconciliation');
  const locale = useLocale();
  const [account, setAccount] = useState<string>(ALL);
  const [paging, setPaging] = useState({ account, page: 1 });
  const page = paging.account === account ? paging.page : 1;
  const { data, isLoading, error, refetch } = useStatements(account === ALL ? null : account, page, PAGE_SIZE);
  const items = data?.items ?? [];
  const pages = data ? Math.max(1, Math.ceil(data.total / PAGE_SIZE)) : 1;
  return (
    <section className="flex h-full min-h-0 flex-col rounded-lg border">
      <header className="flex flex-wrap items-center justify-between gap-2 border-b px-3 py-2">
        <h2 className="text-sm font-semibold">{t('statements.title', { n: data?.total ?? 0 })}</h2>
        <AccountFilter accounts={accounts} value={account} onChange={setAccount} />
      </header>
      <div className="min-h-0 flex-1 overflow-auto">
        {isLoading ? (
          <Spinner />
        ) : error ? (
          <CashLoadError error={error} onRetry={() => refetch()} />
        ) : items.length === 0 ? (
          <p className="p-4 text-center text-xs text-muted-foreground">{t('statements.empty')}</p>
        ) : (
          <table className="w-full text-xs">
            <thead className="sticky top-0 bg-muted text-left">
              <tr>
                <th className="px-3 py-1.5 font-medium">{t('statements.reference')}</th>
                <th className="px-3 py-1.5 font-medium">{t('statements.account')}</th>
                <th className="px-3 py-1.5 font-medium">{t('statements.period')}</th>
                <th className="px-3 py-1.5 text-right font-medium">{t('statements.balances')}</th>
                <th className="px-3 py-1.5 text-right font-medium">{t('statements.lines')}</th>
                <th className="px-3 py-1.5 font-medium">{t('statements.imported')}</th>
              </tr>
            </thead>
            <tbody>
              {items.map((s) => (
                <tr key={s.id} className="border-t">
                  <td className="px-3 py-2">
                    <span className="font-medium">{s.statement_ref}</span>
                    <span className="block text-[11px] text-muted-foreground">{t(`format.${s.format}`)}</span>
                  </td>
                  <td className="whitespace-nowrap px-3 py-2">
                    {s.bank_code}
                    <span className="block text-[11px] text-muted-foreground">{s.entity_code}</span>
                  </td>
                  <td className="whitespace-nowrap px-3 py-2">
                    {formatDate(s.opening_date, locale)} – {formatDate(s.closing_date, locale)}
                    {s.continuity_ok === false && (
                      <span className="flex items-center gap-1 text-[11px] text-destructive">
                        <AlertTriangle className="h-3 w-3" aria-hidden /> {t('import.continuity.broken')}
                      </span>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                    {formatMoney(s.opening_balance, locale)}
                    <span className="block text-[11px] text-muted-foreground">{formatMoney(s.closing_balance, locale)}</span>
                  </td>
                  <td className="whitespace-nowrap px-3 py-2 text-right tabular-nums">
                    {s.lines_count}
                    {s.unmatched > 0 && (
                      <span className="block text-[11px] text-warning-subtle-foreground">{t('statements.unmatched', { n: s.unmatched })}</span>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2">
                    {formatDateTime(s.imported_at, locale)}
                    <span className="block text-[11px] text-muted-foreground">{s.imported_by_name || '—'}</span>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>
      <Pager page={page} pages={pages} onPage={(p) => setPaging({ account, page: p })} />
    </section>
  );
}

export function BankReconciliationDesk() {
  const t = useTranslations('treasury.bankReconciliation');
  const tb = useTranslations('treasury.bank');
  const summary = useReconciliationSummary();
  const accounts = useBankAccounts();
  const [importing, setImporting] = useState(false);
  const accountList = accounts.data ?? [];

  return (
    <div className="dashboard-full-bleed flex h-[calc(100vh-4rem)] flex-col gap-3 px-4 pb-4 pt-4 md:px-6">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold">{t('page.title')}</h1>
          <p className="text-xs text-muted-foreground">{t('page.subtitle')}</p>
        </div>
        <div className="flex items-center gap-2">
          {accounts.error && (
            <Button size="sm" variant="ghost" className="text-destructive" onClick={() => accounts.refetch()}>
              <AlertTriangle className="mr-1 h-4 w-4" aria-hidden /> {t('page.accountsError')}
            </Button>
          )}
          {summary.data?.can_import && (
            <Button size="sm" onClick={() => setImporting(true)}>
              <Upload className="mr-1 h-4 w-4" aria-hidden /> {t('page.import')}
            </Button>
          )}
          <Button
            size="sm"
            variant="outline"
            onClick={() => summary.refetch()}
            disabled={summary.isFetching}
            aria-label={tb('common.refresh')}
          >
            <RefreshCw className={`h-4 w-4 ${summary.isFetching ? 'animate-spin' : ''}`} aria-hidden />
          </Button>
        </div>
      </header>
      <KpiStrip />
      {summary.error ? (
        <div className="min-h-0 flex-1 rounded-lg border">
          <CashLoadError error={summary.error} onRetry={() => summary.refetch()} />
        </div>
      ) : (
        <Tabs defaultValue="queue" className="flex min-h-0 flex-1 flex-col">
          <TabsList className="self-start">
            <TabsTrigger value="queue">{t('tabs.queue', { n: summary.data?.unmatched ?? 0 })}</TabsTrigger>
            <TabsTrigger value="statements">{t('tabs.statements')}</TabsTrigger>
          </TabsList>
          <TabsContent value="queue" className="min-h-0 flex-1">
            <QueueTab accounts={accountList} maxDays={summary.data?.max_days ?? null} />
          </TabsContent>
          <TabsContent value="statements" className="min-h-0 flex-1">
            <StatementsTab accounts={accountList} />
          </TabsContent>
        </Tabs>
      )}
      {importing && <StatementImportDialog onClose={() => setImporting(false)} />}
    </div>
  );
}
