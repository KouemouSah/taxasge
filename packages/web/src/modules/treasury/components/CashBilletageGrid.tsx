/**
 * Billetage grid (phase E) — pieces per XAF denomination, notes and coins
 * kept apart (500 exists as both), plus the checks of a counter drawer.
 * Shows the live total against the expected amount and highlights the gap.
 */

'use client';

import { useId } from 'react';
import { useLocale, useTranslations } from 'next-intl';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { formatXAF } from '@/core/utils/format';
import type { Billetage, CashDenominations } from '../types/cash';
import { billetageTotal, parsePieces, setPieces, variance } from '../utils/cash';

export interface CashTender {
  billetage: Billetage;
  checkCount: number;
  checkTotal: number;
}

interface CashBilletageGridProps {
  denominations: CashDenominations;
  value: CashTender;
  onChange: (next: CashTender) => void;
  /** Expected cash (float + cash payments) and checks of the drawer. */
  expectedCash: number;
  expectedCheck?: number;
  expectedCheckCount?: number;
  /** Field drawers never hold checks. */
  allowChecks: boolean;
  disabled?: boolean;
}

export function CashBilletageGrid({
  denominations,
  value,
  onChange,
  expectedCash,
  expectedCheck = 0,
  expectedCheckCount = 0,
  allowChecks,
  disabled,
}: CashBilletageGridProps) {
  const t = useTranslations('treasuryCash');
  const locale = useLocale();
  const uid = useId();
  const cash = billetageTotal(value.billetage);
  const cashGap = variance(cash, expectedCash);
  const checkGap = variance(value.checkTotal, expectedCheck);

  const column = (kind: 'notes' | 'coins', list: number[]) => (
    <fieldset className="min-w-0 space-y-1" disabled={disabled}>
      <legend className="mb-1 text-xs font-semibold text-muted-foreground">{t(`billetage.${kind}`)}</legend>
      {list.length === 0 ? (
        <p className="text-xs text-muted-foreground">{t('billetage.none')}</p>
      ) : (
        list.map((d) => {
          const id = `${uid}-${kind}-${d}`;
          const pieces = value.billetage[kind][String(d)] ?? 0;
          return (
            <div key={d} className="grid grid-cols-[5.5rem_1fr_6.5rem] items-center gap-2">
              <Label htmlFor={id} className="text-xs tabular-nums">
                {formatXAF(d, locale)}
              </Label>
              <Input
                id={id}
                inputMode="numeric"
                className="h-8 text-right tabular-nums"
                value={pieces ? String(pieces) : ''}
                placeholder="0"
                aria-label={t('billetage.piecesOf', { amount: formatXAF(d, locale) })}
                onChange={(e) =>
                  onChange({ ...value, billetage: setPieces(value.billetage, kind, d, parsePieces(e.target.value)) })
                }
              />
              <span className="text-right text-xs tabular-nums text-muted-foreground">
                {formatXAF(d * pieces, locale)}
              </span>
            </div>
          );
        })
      )}
    </fieldset>
  );

  return (
    <div className="space-y-3">
      <div className="grid gap-4 md:grid-cols-2">
        {column('notes', denominations.notes)}
        {column('coins', denominations.coins)}
      </div>

      {allowChecks && (
        <fieldset className="grid grid-cols-2 gap-3" disabled={disabled}>
          <legend className="sr-only">{t('billetage.checks')}</legend>
          <div className="space-y-1">
            <Label htmlFor={`${uid}-chk-n`} className="text-xs">
              {t('billetage.checkCount', { expected: expectedCheckCount })}
            </Label>
            <Input
              id={`${uid}-chk-n`}
              inputMode="numeric"
              className="h-8 text-right tabular-nums"
              value={value.checkCount ? String(value.checkCount) : ''}
              placeholder="0"
              onChange={(e) => onChange({ ...value, checkCount: parsePieces(e.target.value) })}
            />
          </div>
          <div className="space-y-1">
            <Label htmlFor={`${uid}-chk-t`} className="text-xs">
              {t('billetage.checkTotal', { expected: formatXAF(expectedCheck, locale) })}
            </Label>
            <Input
              id={`${uid}-chk-t`}
              inputMode="numeric"
              className="h-8 text-right tabular-nums"
              value={value.checkTotal ? String(value.checkTotal) : ''}
              placeholder="0"
              onChange={(e) => onChange({ ...value, checkTotal: parsePieces(e.target.value) })}
            />
          </div>
        </fieldset>
      )}

      <dl className="grid grid-cols-3 gap-2 rounded-md border p-2 text-sm" aria-live="polite">
        <div>
          <dt className="text-xs text-muted-foreground">{t('billetage.total')}</dt>
          <dd className="font-semibold tabular-nums">{formatXAF(cash, locale)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">{t('billetage.expected')}</dt>
          <dd className="font-semibold tabular-nums">{formatXAF(expectedCash, locale)}</dd>
        </div>
        <div>
          <dt className="text-xs text-muted-foreground">{t('billetage.gap')}</dt>
          <dd
            className={
              cashGap.state === 'exact'
                ? 'font-semibold tabular-nums text-success-subtle-foreground'
                : 'font-semibold tabular-nums text-destructive'
            }
          >
            {cashGap.amount > 0 ? '+' : ''}
            {formatXAF(cashGap.amount, locale)}
          </dd>
        </div>
        {allowChecks && checkGap.state !== 'exact' && (
          <div className="col-span-3 text-xs text-destructive">
            {t('billetage.checkGap', { amount: formatXAF(checkGap.amount, locale) })}
          </div>
        )}
      </dl>
    </div>
  );
}
