/**
 * Compact ledger + counts of one drawer (agent and supervisor views).
 */

'use client';

import { useLocale, useTranslations } from 'next-intl';
import { Badge } from '@/components/ui/badge';
import { formatXAF } from '@/core/utils/format';
import type { CashSessionDetail } from '../types/cash';

export function CashSessionLedger({ detail }: { detail: CashSessionDetail }) {
  const t = useTranslations('treasuryCash');
  const locale = useLocale();
  return (
    <div className="flex min-h-0 flex-col gap-2">
      <h3 className="text-xs font-semibold text-muted-foreground">
        {t('ledger.title', { count: detail.ledger.length })}
      </h3>
      {detail.ledger.length === 0 ? (
        <p className="text-xs text-muted-foreground">{t('ledger.empty')}</p>
      ) : (
        <ul className="min-h-0 flex-1 divide-y overflow-y-auto rounded-md border text-xs">
          {detail.ledger.map((l) => (
            <li key={l.id} className="grid grid-cols-[1fr_auto_auto] items-center gap-2 px-2 py-1">
              <span className="truncate font-mono">{l.payment_reference || l.receipt_number || '—'}</span>
              <Badge variant="outline" className="text-[11px]">
                {t(`method.${l.method === 'check' ? 'check' : 'cash'}`)}
              </Badge>
              <span className={l.amount < 0 ? 'tabular-nums text-destructive' : 'tabular-nums'}>
                {formatXAF(l.amount, locale)}
              </span>
              {l.entry_type === 'reversal' && l.reason && (
                <span className="col-span-3 text-[11px] text-muted-foreground">{l.reason}</span>
              )}
            </li>
          ))}
        </ul>
      )}
      {detail.counts.length > 0 && (
        <div className="space-y-1">
          <h3 className="text-xs font-semibold text-muted-foreground">{t('ledger.counts')}</h3>
          <ul className="space-y-1 text-xs">
            {detail.counts.map((c) => (
              <li key={`${c.role}-${c.count_no}`} className="flex flex-wrap items-center justify-between gap-2">
                <span>
                  {t(`countRole.${c.role === 'declared' ? 'declared' : 'counted'}`, { n: c.count_no })}
                  {c.counted_by_name ? ` · ${c.counted_by_name}` : ''}
                </span>
                <span className="tabular-nums">
                  {formatXAF(c.cash_total, locale)}
                  {c.variance !== null && c.variance !== 0 && (
                    <span className="ml-2 text-destructive">
                      ({c.variance > 0 ? '+' : ''}
                      {formatXAF(c.variance, locale)})
                    </span>
                  )}
                </span>
                {c.justification && <span className="w-full text-[11px] text-muted-foreground">{c.justification}</span>}
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}

/** Status badge of a drawer. */
export function CashStatusBadge({ status }: { status: string }) {
  const t = useTranslations('treasuryCash');
  const tone =
    status === 'booked'
      ? 'bg-success-subtle text-success-subtle-foreground'
      : status === 'discrepancy'
        ? 'bg-destructive-subtle text-destructive-subtle-foreground'
        : status === 'remitted'
          ? 'bg-info-subtle text-info-subtle-foreground'
          : 'bg-warning-subtle text-warning-subtle-foreground';
  return <Badge className={`border-0 ${tone}`}>{t(`status.${status}`)}</Badge>;
}
