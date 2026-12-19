/**
 * "Rapports caisse" (phase E) — cash KPIs, risks by agent, by site, by
 * beneficiary entity, daily bookings and the cash journal export.
 * Data: GET /treasury/cash/stats (scope applied server side).
 */

'use client';

import { useMemo, useState } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import { Download, Loader2, Lock } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { useMutation } from '@tanstack/react-query';
import { useToast } from '@/hooks/use-toast';
import { extractApiError } from '@/core/api/errors';
import { formatXAF } from '@/core/utils/format';
import { treasuryApi } from '../services/api';
import { saveBlob } from '../services/cashApi';
import { CashLoadError } from './CashLoadError';
import { useCashStats } from '../hooks/useCash';
import { useTreasuryLocations } from '../hooks/useTreasuryLocations';
import type { ExportFormat } from '../types/treasury';
import { barPercent, cleanRateDisplay, isoDay, sessionsToCount, splitHours } from '../utils/cash';

const JOURNAL_FORMATS: ExportFormat[] = ['pdf', 'xlsx', 'csv', 'json'];

export function CashReports() {
  const t = useTranslations('treasuryCash');
  const locale = useLocale();
  const { toast } = useToast();
  const today = new Date();
  const monthStart = new Date(today.getFullYear(), today.getMonth(), 1);
  const [from, setFrom] = useState(isoDay(monthStart));
  const [to, setTo] = useState(isoDay(today));
  const [site, setSite] = useState('any');
  const [format, setFormat] = useState<ExportFormat>('pdf');
  const locations = useTreasuryLocations();
  const stats = useCashStats({ date_from: from, date_to: to, site_id: site === 'any' ? undefined : site });
  const s = stats.data;

  const journal = useMutation({
    mutationFn: async () => {
      const exp = await treasuryApi.generateExport({ exportType: 'cash_journal', exportFormat: format, periodStart: from, periodEnd: to });
      return treasuryApi.downloadExport(exp.id);
    },
    onSuccess: ({ blob, fileName }) => saveBlob(blob, fileName),
    onError: (e) => toast({ title: t('errors.title'), description: extractApiError(e, locale as 'es').message, variant: 'destructive' }),
  });

  const dailyMax = useMemo(() => Math.max(0, ...(s?.daily ?? []).map((d) => d.cash_booked)), [s?.daily]);
  const benMax = useMemo(() => Math.max(0, ...(s?.by_beneficiary ?? []).map((b) => b.amount_booked)), [s?.by_beneficiary]);

  return (
    <div className="flex h-full min-h-0 flex-col gap-3">
      <div role="search" className="flex flex-wrap items-end gap-2" aria-label={t('reports.filters')}>
        <div className="space-y-1">
          <Label htmlFor="cash-from" className="text-xs">{t('reports.from')}</Label>
          <Input id="cash-from" type="date" className="h-8" value={from} max={to} onChange={(e) => setFrom(e.target.value)} />
        </div>
        <div className="space-y-1">
          <Label htmlFor="cash-to" className="text-xs">{t('reports.to')}</Label>
          <Input id="cash-to" type="date" className="h-8" value={to} min={from} onChange={(e) => setTo(e.target.value)} />
        </div>
        <div className="w-48 space-y-1">
          <Label className="text-xs">{t('filters.site')}</Label>
          <Select value={site} onValueChange={setSite}>
            <SelectTrigger className="h-8 text-xs" aria-label={t('filters.site')}><SelectValue /></SelectTrigger>
            <SelectContent>
              <SelectItem value="any">{t('filters.anySite')}</SelectItem>
              {(locations.data ?? []).map((l) => <SelectItem key={l.id} value={l.id}>{l.location_name}</SelectItem>)}
            </SelectContent>
          </Select>
        </div>
        <div className="ml-auto flex items-end gap-2">
          <div className="w-28 space-y-1">
            <Label className="text-xs">{t('reports.format')}</Label>
            <Select value={format} onValueChange={(v) => setFormat(v as ExportFormat)}>
              <SelectTrigger className="h-8 text-xs" aria-label={t('reports.format')}><SelectValue /></SelectTrigger>
              <SelectContent>
                {JOURNAL_FORMATS.map((f) => <SelectItem key={f} value={f}>{t(`reports.formats.${f}`)}</SelectItem>)}
              </SelectContent>
            </Select>
          </div>
          <Button size="sm" disabled={journal.isPending} onClick={() => journal.mutate()}>
            {journal.isPending ? <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden /> : <Download className="mr-1 h-4 w-4" aria-hidden />}
            {t('reports.journal')}
          </Button>
        </div>
      </div>

      {stats.isLoading ? (
        <div className="flex flex-1 items-center justify-center" role="status"><Loader2 className="h-5 w-5 animate-spin" aria-label={t('common.loading')} /></div>
      ) : stats.isError || !s ? (
        <div className="flex-1"><CashLoadError error={stats.error} onRetry={() => stats.refetch()} /></div>
      ) : (
        <>
          <dl className="grid grid-cols-2 gap-2 md:grid-cols-4 xl:grid-cols-8">
            {[
              [t('kpi.unremitted'), formatXAF(s.totals.cash_unremitted, locale)],
              [t('kpi.toCount', { count: sessionsToCount(s.totals) }), formatXAF(s.totals.cash_remitted_pending, locale)],
              [t('kpi.booked'), formatXAF(s.totals.cash_booked, locale)],
              [t('kpi.checks'), formatXAF(s.totals.checks_booked, locale)],
              [t('kpi.variance'), formatXAF(s.totals.variance_total, locale)],
              [t('kpi.cleanRate'), (() => { const r = cleanRateDisplay(s.totals.clean_rate, s.totals.sessions_booked); return r === null ? '—' : `${r} %`; })()],
              [t('kpi.delay'), (() => { const h = splitHours(s.totals.avg_remittance_delay_hours); return h ? t('reports.duration', { days: h.days, hours: h.hours }) : '—'; })()],
              [t('kpi.blocked'), String(s.totals.blocked_agents)],
            ].map(([k, v]) => (
              <div key={k} className="rounded-lg border p-2">
                <dt className="text-[11px] text-muted-foreground">{k}</dt>
                <dd className="text-sm font-semibold tabular-nums">{v}</dd>
              </div>
            ))}
          </dl>

          <div className="grid min-h-0 flex-1 gap-3 lg:grid-cols-3">
            <section className="flex min-h-0 flex-col rounded-lg border p-2 lg:col-span-2" aria-labelledby="cash-agents">
              <h2 id="cash-agents" className="mb-1 text-xs font-semibold">{t('reports.byAgent')}</h2>
              <div className="min-h-0 flex-1 overflow-y-auto">
                <table className="w-full text-xs">
                  <thead className="sticky top-0 bg-background text-left text-muted-foreground">
                    <tr>
                      <th className="py-1">{t('reports.agent')}</th>
                      <th>{t('reports.kind')}</th>
                      <th className="text-right">{t('kpi.unremitted')}</th>
                      <th className="text-right">{t('reports.oldest')}</th>
                      <th className="text-right">{t('kpi.variance')}</th>
                      <th className="text-right">{t('reports.sessions')}</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y">
                    {s.by_agent.length === 0 ? (
                      <tr><td colSpan={6} className="py-4 text-center text-muted-foreground">{t('reports.empty')}</td></tr>
                    ) : s.by_agent.map((a) => {
                      const h = splitHours(a.oldest_unremitted_hours);
                      return (
                        <tr key={`${a.agent_id}-${a.kind}`}>
                          <td className="py-1">
                            <span className="flex items-center gap-1">
                              {a.blocked && <Lock className="h-3 w-3 text-destructive" aria-label={t('reports.blocked')} />}
                              {a.agent_name ?? '—'}
                            </span>
                          </td>
                          <td>{t(`kind.${a.kind}`)}</td>
                          <td className="text-right tabular-nums">{formatXAF(a.cash_unremitted, locale)}</td>
                          <td className="text-right tabular-nums">{h ? t('reports.duration', { days: h.days, hours: h.hours }) : '—'}</td>
                          <td className={a.variance_total ? 'text-right tabular-nums text-destructive' : 'text-right tabular-nums'}>{formatXAF(a.variance_total, locale)}</td>
                          <td className="text-right tabular-nums">{a.sessions_booked}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </section>

            <section className="flex min-h-0 flex-col gap-2 rounded-lg border p-2" aria-labelledby="cash-ben">
              <h2 id="cash-ben" className="text-xs font-semibold">{t('reports.byBeneficiary')}</h2>
              <ul className="space-y-1 text-xs">
                {s.by_beneficiary.map((b) => (
                  <li key={b.entity_code}>
                    <span className="flex justify-between"><span>{b.entity_code}</span><span className="tabular-nums">{formatXAF(b.amount_booked, locale)}</span></span>
                    <span className="block h-1.5 rounded bg-muted"><span className="block h-1.5 rounded bg-primary" style={{ width: `${barPercent(b.amount_booked, benMax)}%` }} /></span>
                  </li>
                ))}
              </ul>
              <h2 className="mt-2 text-xs font-semibold">{t('reports.bySite')}</h2>
              <ul className="min-h-0 flex-1 space-y-1 overflow-y-auto text-xs">
                {s.by_site.map((x) => (
                  <li key={`${x.site_id}-${x.entity_code}`} className="flex justify-between gap-2">
                    <span className="truncate">{x.site_name ?? x.entity_code}</span>
                    <span className="tabular-nums">{formatXAF(x.cash_booked, locale)}{x.sessions_discrepancy > 0 && <span className="ml-1 text-destructive">({x.sessions_discrepancy})</span>}</span>
                  </li>
                ))}
              </ul>
            </section>
          </div>

          <section className="rounded-lg border p-2" aria-labelledby="cash-daily">
            <h2 id="cash-daily" className="mb-1 text-xs font-semibold">{t('reports.daily')}</h2>
            {s.daily.length === 0 ? (
              <p className="text-xs text-muted-foreground">{t('reports.empty')}</p>
            ) : (
              <ol className="flex h-24 items-end gap-1" aria-label={t('reports.daily')}>
                {s.daily.map((d) => (
                  <li key={d.date} className="flex h-full min-w-0 flex-1 flex-col justify-end"
                    title={`${new Date(d.date).toLocaleDateString(locale)} · ${formatXAF(d.cash_booked, locale)}`}>
                    <span className={d.variance_total ? 'block rounded-t bg-destructive' : 'block rounded-t bg-primary'}
                      style={{ height: `${Math.max(2, barPercent(d.cash_booked, dailyMax))}%` }} />
                    <span className="sr-only">{new Date(d.date).toLocaleDateString(locale)}: {formatXAF(d.cash_booked, locale)}</span>
                  </li>
                ))}
              </ol>
            )}
          </section>
        </>
      )}
    </div>
  );
}
