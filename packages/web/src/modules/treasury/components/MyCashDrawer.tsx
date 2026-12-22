/**
 * "Ma caisse" (phase E) — the agent's drawer.
 *
 * Left: drawers of the day (open / to remit / awaiting count) and the block
 * banner. Centre: open (optional float), close, remit with billetage, remit
 * QR for a field drawer. Right: ledger of the selected drawer, arqueo PDF
 * once booked. No page scroll: every column scrolls inside itself.
 */

'use client';

import { useEffect, useMemo, useRef, useState } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import { useQuery } from '@tanstack/react-query';
import { Download, Loader2, Lock, Wallet } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Textarea } from '@/components/ui/textarea';
import { formatXAF } from '@/core/utils/format';
import { useArqueoDownload, useCashAgentActions, useCashCurrent, useCashSession } from '../hooks/useCash';
import { cashApi } from '../services/cashApi';
import type { CashKind, CashSession } from '../types/cash';
import { emptyBilletage, expectsChecks, parseDenominations, parsePieces, splitHours, hoursSince } from '../utils/cash';
import { CashBilletageGrid, type CashTender } from './CashBilletageGrid';
import { CashSessionLedger, CashStatusBadge } from './CashSessionLedger';
import { CashLoadError } from './CashLoadError';

const emptyTender = (): CashTender => ({ billetage: emptyBilletage(), checkCount: 0, checkTotal: 0 });
/** Statuses for which the API issues a remittance QR (CASH_NOT_REMITTABLE otherwise). */
const QR_STATUSES = new Set<CashSession['status']>(['open', 'closed', 'remitted', 'discrepancy']);

export function MyCashDrawer() {
  const t = useTranslations('treasuryCash');
  const locale = useLocale();
  const current = useCashCurrent();
  const { open, close, remit } = useCashAgentActions();
  const arqueo = useArqueoDownload();

  const [kind, setKind] = useState<CashKind>('counter');
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [floatInput, setFloatInput] = useState('');
  const [closeNotes, setCloseNotes] = useState('');
  const [tender, setTender] = useState<CashTender>(emptyTender);
  const openKey = useRef<string>(crypto.randomUUID());
  const remitKey = useRef<string>(crypto.randomUUID());

  const data = current.data;
  const denominations = useMemo(() => parseDenominations(data?.denominations), [data?.denominations]);
  const sessions = useMemo(() => (data?.sessions ?? []).filter((s) => s.kind === kind), [data?.sessions, kind]);
  const hasField = (data?.sessions ?? []).some((s) => s.kind === 'field');
  const block = data?.blocks?.[kind];
  const openSession = data?.open?.[kind] ?? null;

  useEffect(() => {
    if (selectedId && sessions.some((s) => s.id === selectedId)) return;
    setSelectedId(sessions[0]?.id ?? null);
  }, [sessions, selectedId]);

  const selected: CashSession | null = sessions.find((s) => s.id === selectedId) ?? null;
  const detail = useCashSession(selectedId);
  const qr = useQuery({
    queryKey: ['treasury-cash-remit-qr', selected?.id],
    queryFn: () => cashApi.remitQr(selected!.id),
    enabled: !!selected && selected.kind === 'field' && QR_STATUSES.has(selected.status),
    staleTime: 5 * 60_000,
  });

  useEffect(() => {
    setTender(emptyTender());
    remitKey.current = crypto.randomUUID();
  }, [selectedId]);

  if (current.isLoading) {
    return (
      <div className="flex h-full items-center justify-center text-muted-foreground" role="status">
        <Loader2 className="mr-2 h-5 w-5 animate-spin" aria-hidden />
        {t('common.loading')}
      </div>
    );
  }
  if (current.isError || !data) {
    return <CashLoadError error={current.error} onRetry={() => current.refetch()} />;
  }

  const expectedCash = selected ? (selected.opening_float || 0) + (selected.expected_cash || 0) : 0;
  const overdue = splitHours(hoursSince(block?.overdue_since ?? null));

  return (
    <div className="grid h-full min-h-0 gap-3 lg:grid-cols-[18rem_1fr_20rem]">
      {/* Drawers + block */}
      <section className="flex min-h-0 flex-col gap-2 rounded-lg border p-3" aria-labelledby="cash-drawers">
        <div className="flex items-center justify-between">
          <h2 id="cash-drawers" className="flex items-center gap-2 text-sm font-semibold">
            <Wallet className="h-4 w-4" aria-hidden /> {t('agent.drawers')}
          </h2>
          {hasField && (
            <div className="flex gap-1" role="group" aria-label={t('agent.kind')}>
              {(['counter', 'field'] as const).map((k) => (
                <Button key={k} size="sm" variant={kind === k ? 'default' : 'outline'} className="h-7 px-2 text-xs"
                  aria-pressed={kind === k} onClick={() => setKind(k)}>
                  {t(`kind.${k}`)}
                </Button>
              ))}
            </div>
          )}
        </div>

        {block?.blocked && (
          <div className="rounded-md bg-destructive-subtle p-2 text-xs text-destructive-subtle-foreground" role="alert">
            <p className="flex items-center gap-1 font-semibold">
              <Lock className="h-3.5 w-3.5" aria-hidden /> {t(`block.${block.reason === 'CASH_BLOCKED_CEILING' ? 'ceiling' : 'unremitted'}`)}
            </p>
            <p>
              {block.reason === 'CASH_BLOCKED_CEILING'
                ? t('block.ceilingDetail', { held: formatXAF(block.held, locale), max: formatXAF(block.max_held ?? 0, locale) })
                : t('block.unremittedDetail', { hours: block.max_hours, days: overdue?.days ?? 0, rest: overdue?.hours ?? 0 })}
            </p>
            <p className="mt-1">{t('block.contact')}</p>
          </div>
        )}
        {!block?.blocked && block?.lifted_until && (
          <p className="rounded-md bg-warning-subtle p-2 text-xs text-warning-subtle-foreground">
            {t('block.lifted', { until: new Date(block.lifted_until).toLocaleString(locale) })}
          </p>
        )}

        {sessions.length === 0 ? (
          <p className="text-xs text-muted-foreground">{t('agent.noDrawer')}</p>
        ) : (
          <ul className="min-h-0 flex-1 space-y-1 overflow-y-auto">
            {sessions.map((s) => (
              <li key={s.id}>
                <button type="button" onClick={() => setSelectedId(s.id)} aria-current={s.id === selectedId}
                  className={`w-full rounded-md border p-2 text-left text-xs ${s.id === selectedId ? 'border-primary bg-primary-subtle' : ''}`}>
                  <span className="flex items-center justify-between gap-2">
                    <span className="font-mono">{s.session_number}</span>
                    <CashStatusBadge status={s.status} />
                  </span>
                  <span className="mt-1 flex justify-between text-muted-foreground">
                    <span>{new Date(s.opened_at).toLocaleDateString(locale)}</span>
                    <span className="tabular-nums">{formatXAF((s.opening_float || 0) + (s.expected_cash || 0), locale)}</span>
                  </span>
                </button>
              </li>
            ))}
          </ul>
        )}

        {!openSession && kind === 'counter' && (
          <form className="space-y-2 border-t pt-2"
            onSubmit={(e) => {
              e.preventDefault();
              open.mutate({ kind, openingFloat: parsePieces(floatInput) || null, key: openKey.current },
                { onSuccess: () => { openKey.current = crypto.randomUUID(); setFloatInput(''); } });
            }}>
            <Label htmlFor="cash-float" className="text-xs">{t('agent.openingFloat')}</Label>
            <div className="flex gap-2">
              <Input id="cash-float" inputMode="numeric" className="h-8 text-right tabular-nums" placeholder="0"
                value={floatInput} onChange={(e) => setFloatInput(e.target.value.replace(/\D/g, ''))} />
              <Button type="submit" size="sm" disabled={open.isPending || !!block?.blocked}>
                {open.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
                {t('agent.open')}
              </Button>
            </div>
            <p className="text-[11px] text-muted-foreground">{t('agent.autoOpenHint')}</p>
          </form>
        )}
      </section>

      {/* Actions on the selected drawer */}
      <section className="flex min-h-0 flex-col gap-3 overflow-y-auto rounded-lg border p-3" aria-labelledby="cash-action">
        <h2 id="cash-action" className="text-sm font-semibold">
          {selected ? t('agent.drawerTitle', { number: selected.session_number }) : t('agent.noSelection')}
        </h2>
        {selected && (
          <dl className="grid grid-cols-2 gap-2 text-sm md:grid-cols-4">
            <div><dt className="text-xs text-muted-foreground">{t('fields.float')}</dt><dd className="tabular-nums">{formatXAF(selected.opening_float, locale)}</dd></div>
            <div><dt className="text-xs text-muted-foreground">{t('fields.cash')}</dt><dd className="tabular-nums">{formatXAF(selected.expected_cash, locale)}</dd></div>
            {expectsChecks(selected) && <div><dt className="text-xs text-muted-foreground">{t('fields.checks')}</dt><dd className="tabular-nums">{selected.check_count} · {formatXAF(selected.expected_check, locale)}</dd></div>}
            <div><dt className="text-xs text-muted-foreground">{t('fields.payments')}</dt><dd className="tabular-nums">{selected.payments_count}</dd></div>
          </dl>
        )}

        {selected?.status === 'open' && (
          <div className="space-y-2 rounded-md border p-2">
            <p className="text-xs text-muted-foreground">{t('agent.closeHint')}</p>
            <Label htmlFor="cash-close-notes" className="text-xs">{t('agent.closeNotes')}</Label>
            <Textarea id="cash-close-notes" rows={2} maxLength={1000} value={closeNotes} onChange={(e) => setCloseNotes(e.target.value)} />
            <Button size="sm" variant="outline" disabled={close.isPending}
              onClick={() => close.mutate({ kind: selected.kind, notes: closeNotes }, { onSuccess: () => setCloseNotes('') })}>
              {close.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
              {t('agent.close')}
            </Button>
          </div>
        )}

        {selected?.status === 'closed' && (
          <form className="space-y-3"
            onSubmit={(e) => {
              e.preventDefault();
              remit.mutate({
                sessionId: selected.id,
                input: { billetage: tender.billetage, check_count: tender.checkCount, check_total: tender.checkTotal },
                key: remitKey.current,
              });
            }}>
            <p className="text-xs text-muted-foreground">{t('agent.remitHint')}</p>
            <CashBilletageGrid
              denominations={denominations}
              value={tender}
              onChange={setTender}
              expectedCash={expectedCash}
              expectedCheck={selected.expected_check}
              expectedCheckCount={selected.check_count}
              allowChecks={expectsChecks(selected)}
              disabled={remit.isPending}
            />
            <Button type="submit" disabled={remit.isPending}>
              {remit.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
              {t('agent.remit')}
            </Button>
          </form>
        )}

        {selected && (selected.status === 'remitted' || selected.status === 'discrepancy') && (
          <p className="rounded-md bg-info-subtle p-2 text-xs text-info-subtle-foreground">
            {t(selected.status === 'remitted' ? 'agent.awaitingCount' : 'agent.inDiscrepancy')}
          </p>
        )}

        {selected?.kind === 'field' && QR_STATUSES.has(selected.status) && (
          <div className="flex flex-col items-center gap-1 rounded-md border p-2">
            <p className="text-xs text-muted-foreground">{t('agent.qrHint')}</p>
            {qr.isLoading ? (
              <Loader2 className="h-5 w-5 animate-spin" aria-hidden />
            ) : qr.data?.qr_png_base64 ? (
              <img src={`data:image/png;base64,${qr.data.qr_png_base64}`} alt={t('agent.qrAlt')} className="h-40 w-40" />
            ) : (
              qr.data && <code className="break-all text-[11px]">{qr.data.payload}</code>
            )}
          </div>
        )}
      </section>

      {/* Ledger */}
      <section className="flex min-h-0 flex-col gap-2 rounded-lg border p-3" aria-label={t('ledger.region')}>
        {detail.isLoading && selectedId ? (
          <Loader2 className="h-5 w-5 animate-spin" aria-hidden />
        ) : detail.data ? (
          <>
            <CashSessionLedger detail={detail.data} />
            {detail.data.arqueo_available && (
              <Button size="sm" variant="outline" disabled={arqueo.isPending} onClick={() => arqueo.mutate(detail.data!.id)}>
                <Download className="mr-1 h-4 w-4" aria-hidden /> {t('common.arqueo')}
              </Button>
            )}
          </>
        ) : (
          <p className="text-xs text-muted-foreground">{t('ledger.empty')}</p>
        )}
      </section>
    </div>
  );
}
