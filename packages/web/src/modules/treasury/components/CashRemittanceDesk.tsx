/**
 * "Remises à compter" (phase E) — supervisor desk.
 *
 * Left: queue (status / kind / site filters, keyset pagination) and the
 * remittance QR input (USB/Bluetooth scanner or paste). Right: the drawer
 * with its ledger, the count form (billetage), the four-eyes resolution of a
 * discrepancy, the lift of an agent block and the arqueo PDF once booked.
 * Segregation of duties is enforced by the API (CASH_SELF_COUNT,
 * CASH_RESOLVER_IS_COUNTER): the messages come back translated.
 */

'use client';

import { useMemo, useState, type KeyboardEvent } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import { Download, Loader2, ScanLine, Unlock } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { formatXAF } from '@/core/utils/format';
import { useTreasuryLocations } from '../hooks/useTreasuryLocations';
import {
  useArqueoDownload,
  useCashCurrent,
  useCashQueue,
  useCashSession,
  useCashSupervisorActions,
} from '../hooks/useCash';
import type { CashKind, CashSessionStatus } from '../types/cash';
import { expectsChecks, parseCashQr, parseDenominations } from '../utils/cash';
import { CashCountForm } from './CashCountForm';
import { CashLoadError } from './CashLoadError';
import { CashReasonForm } from './CashReasonForm';
import { CashSessionLedger, CashStatusBadge } from './CashSessionLedger';

const STATUS_FILTERS: ReadonlyArray<{ key: string; statuses: CashSessionStatus[] }> = [
  { key: 'toCount', statuses: ['remitted', 'discrepancy'] },
  { key: 'remitted', statuses: ['remitted'] },
  { key: 'discrepancy', statuses: ['discrepancy'] },
  { key: 'closed', statuses: ['open', 'closed'] },
  { key: 'booked', statuses: ['booked'] },
];

export function CashRemittanceDesk() {
  const t = useTranslations('treasuryCash');
  const locale = useLocale();
  const [statusKey, setStatusKey] = useState('toCount');
  const [kind, setKind] = useState<CashKind | 'any'>('any');
  const [site, setSite] = useState<string>('any');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [scan, setScan] = useState('');
  const [scanError, setScanError] = useState<string | null>(null);

  const statuses = STATUS_FILTERS.find((f) => f.key === statusKey)?.statuses ?? ['remitted', 'discrepancy'];
  const queue = useCashQueue({ status: statuses, kind: kind === 'any' ? undefined : kind, site: site === 'any' ? undefined : site });
  const items = useMemo(() => queue.data?.pages.flatMap((p) => p.items) ?? [], [queue.data]);
  const counts = queue.data?.pages[0]?.counts ?? {};
  const detail = useCashSession(selectedId);
  const { resolve, lift, lookup } = useCashSupervisorActions();
  const arqueo = useArqueoDownload();
  const locations = useTreasuryLocations();
  // Denominations come with the caller's own drawer view; a supervisor
  // without cash_session.manage gets a 403 and falls back to the defaults
  // carried by the declared count.
  const config = useCashCurrent(true, true);
  const d = detail.data;
  const declared = d?.counts.find((c) => c.role === 'declared');
  const denominations = useMemo(() => {
    const fromConfig = parseDenominations(config.data?.denominations);
    if (fromConfig.notes.length || fromConfig.coins.length) return fromConfig;
    return parseDenominations({
      notes: Object.keys(declared?.denominations?.notes ?? {}),
      coins: Object.keys(declared?.denominations?.coins ?? {}),
    });
  }, [config.data?.denominations, declared]);

  const onScan = () => {
    const payload = parseCashQr(scan);
    if (!payload) {
      setScanError(t('supervisor.qrInvalid'));
      return;
    }
    setScanError(null);
    lookup.mutate(payload, {
      onSuccess: (s) => {
        setSelectedId(s.id);
        setScan('');
      },
    });
  };

  const countable = d && (d.status === 'remitted' || d.status === 'discrepancy');

  return (
    <div className="grid h-full min-h-0 gap-3 lg:grid-cols-[24rem_1fr]">
      <section className="flex min-h-0 flex-col gap-2 rounded-lg border p-3" aria-labelledby="cash-queue">
        <h2 id="cash-queue" className="text-sm font-semibold">{t('supervisor.queue')}</h2>
        <div className="space-y-1">
          <Label htmlFor="cash-scan" className="text-xs">{t('supervisor.scanLabel')}</Label>
          <div className="flex gap-2">
            <Input id="cash-scan" value={scan} autoComplete="off" placeholder={t('supervisor.scanPlaceholder')}
              aria-invalid={!!scanError} onChange={(e) => setScan(e.target.value)}
              onKeyDown={(e: KeyboardEvent<HTMLInputElement>) => { if (e.key === 'Enter') { e.preventDefault(); onScan(); } }} />
            <Button size="sm" variant="outline" onClick={onScan} disabled={lookup.isPending} aria-label={t('supervisor.scan')}>
              {lookup.isPending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : <ScanLine className="h-4 w-4" aria-hidden />}
            </Button>
          </div>
          {scanError && <p className="text-xs text-destructive" role="alert">{scanError}</p>}
        </div>

        <div className="grid grid-cols-3 gap-2">
          <Select value={statusKey} onValueChange={setStatusKey}>
            <SelectTrigger className="h-8 text-xs" aria-label={t('filters.status')}><SelectValue /></SelectTrigger>
            <SelectContent>
              {STATUS_FILTERS.map((f) => <SelectItem key={f.key} value={f.key}>{t(`filters.${f.key}`)}</SelectItem>)}
            </SelectContent>
          </Select>
          <Select value={kind} onValueChange={(v) => setKind(v as CashKind | 'any')}>
            <SelectTrigger className="h-8 text-xs" aria-label={t('filters.kind')}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="any">{t('filters.anyKind')}</SelectItem>
              <SelectItem value="counter">{t('kind.counter')}</SelectItem>
              <SelectItem value="field">{t('kind.field')}</SelectItem>
            </SelectContent>
          </Select>
          <Select value={site} onValueChange={setSite}>
            <SelectTrigger className="h-8 text-xs" aria-label={t('filters.site')}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="any">{t('filters.anySite')}</SelectItem>
              {(locations.data ?? []).map((l) => <SelectItem key={l.id} value={l.id}>{l.location_name}</SelectItem>)}
            </SelectContent>
          </Select>
        </div>

        <p className="flex flex-wrap gap-2 text-[11px] text-muted-foreground">
          {Object.entries(counts).map(([s, c]) => (
            <span key={s}>{t(`status.${s}`)}: {c.count} · {formatXAF(c.amount, locale)}</span>
          ))}
        </p>

        {queue.isLoading ? (
          <div className="flex justify-center py-6" role="status"><Loader2 className="h-5 w-5 animate-spin" aria-label={t('common.loading')} /></div>
        ) : queue.isError ? (
          <CashLoadError error={queue.error} onRetry={() => queue.refetch()} />
        ) : items.length === 0 ? (
          <p className="py-6 text-center text-xs text-muted-foreground">{t('supervisor.empty')}</p>
        ) : (
          <ul className="min-h-0 flex-1 space-y-1 overflow-y-auto">
            {items.map((i) => (
              <li key={i.id}>
                <button type="button" onClick={() => setSelectedId(i.id)} aria-current={i.id === selectedId}
                  className={`w-full rounded-md border p-2 text-left text-xs ${i.id === selectedId ? 'border-primary bg-primary-subtle' : ''}`}>
                  <span className="flex items-center justify-between gap-2">
                    <span className="truncate font-medium">{i.agent_name ?? '—'}</span>
                    <CashStatusBadge status={i.status} />
                  </span>
                  <span className="mt-1 flex justify-between gap-2 text-muted-foreground">
                    <span className="truncate">{t(`kind.${i.kind}`)} · {i.site_name ?? i.entity_code}</span>
                    <span className="tabular-nums">{formatXAF(i.expected_total, locale)}</span>
                  </span>
                </button>
              </li>
            ))}
            {queue.hasNextPage && (
              <li>
                <Button size="sm" variant="ghost" className="w-full" disabled={queue.isFetchingNextPage} onClick={() => queue.fetchNextPage()}>
                  {queue.isFetchingNextPage && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
                  {t('common.more')}
                </Button>
              </li>
            )}
          </ul>
        )}
      </section>

      <section className="flex min-h-0 flex-col gap-3 overflow-y-auto rounded-lg border p-3" aria-labelledby="cash-detail">
        {!selectedId ? (
          <p id="cash-detail" className="m-auto text-sm text-muted-foreground">{t('supervisor.selectHint')}</p>
        ) : detail.isLoading ? (
          <div className="m-auto" role="status"><Loader2 className="h-5 w-5 animate-spin" aria-label={t('common.loading')} /></div>
        ) : detail.isError || !d ? (
          <p className="m-auto text-sm text-destructive" role="alert">{t('common.loadError')}</p>
        ) : (
          <>
            <div className="flex flex-wrap items-center justify-between gap-2">
              <h2 id="cash-detail" className="text-sm font-semibold">
                {d.session_number} · {d.agent_name ?? '—'} · {d.site_name ?? d.entity_code}
              </h2>
              <CashStatusBadge status={d.status} />
            </div>
            <dl className="grid grid-cols-2 gap-2 text-sm md:grid-cols-4">
              <div><dt className="text-xs text-muted-foreground">{t('fields.expected')}</dt><dd className="tabular-nums">{formatXAF(d.expected_cash_total, locale)}</dd></div>
              <div><dt className="text-xs text-muted-foreground">{t('fields.declared')}</dt><dd className="tabular-nums">{d.declared_cash === null ? '—' : formatXAF(d.declared_cash, locale)}</dd></div>
              {expectsChecks(d) && <div><dt className="text-xs text-muted-foreground">{t('fields.checks')}</dt><dd className="tabular-nums">{d.check_count} · {formatXAF(d.expected_check, locale)}</dd></div>}
              <div><dt className="text-xs text-muted-foreground">{t('fields.variance')}</dt><dd className={d.variance ? 'tabular-nums text-destructive' : 'tabular-nums'}>{d.variance === null ? '—' : formatXAF(d.variance, locale)}</dd></div>
            </dl>

            <div className="grid min-h-0 gap-3 xl:grid-cols-[1fr_18rem]">
              <div className="space-y-3">
                {countable && <CashCountForm detail={d} denominations={denominations} />}

                {d.status === 'discrepancy' && (
                  <div className="rounded-md border border-destructive p-2">
                    <CashReasonForm
                      label={t('supervisor.resolveTitle')}
                      hint={t('supervisor.resolveHint')}
                      submitLabel={t('supervisor.resolve')}
                      pending={resolve.isPending}
                      destructive
                      onConfirm={(justification) => resolve.mutate({ sessionId: d.id, justification })}
                    />
                  </div>
                )}

                {(d.status === 'open' || d.status === 'closed') && (
                  <div className="rounded-md border p-2">
                    <h3 className="mb-1 flex items-center gap-1 text-xs font-semibold"><Unlock className="h-3.5 w-3.5" aria-hidden />{t('supervisor.liftTitle')}</h3>
                    <CashReasonForm
                      label={t('supervisor.liftReason')}
                      hint={t('supervisor.liftHint')}
                      submitLabel={t('supervisor.lift')}
                      pending={lift.isPending}
                      maxLength={1000}
                      onConfirm={(reason, reset) => lift.mutate({ agentId: d.agent_id, kind: d.kind, reason }, { onSuccess: reset })}
                    />
                  </div>
                )}

                {d.arqueo_available && (
                  <Button size="sm" variant="outline" disabled={arqueo.isPending} onClick={() => arqueo.mutate(d.id)}>
                    <Download className="mr-1 h-4 w-4" aria-hidden /> {t('common.arqueo')}
                  </Button>
                )}
              </div>
              <CashSessionLedger detail={d} />
            </div>
          </>
        )}
      </section>
    </div>
  );
}
