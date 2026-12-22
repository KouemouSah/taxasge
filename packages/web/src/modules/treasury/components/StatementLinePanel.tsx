/**
 * Manual reconciliation of one bank statement line (F4): its details, the
 * candidates the API proposes (credits ↔ deposits in transit / gateway
 * notifications, debits ↔ executed reversements) and the justified actions
 * — match, ignore (bank fees, interest…) or dispute. Every action carries a
 * note (≥ 10 characters); a matched line can only be disputed.
 */

'use client';

import { useCallback, useMemo, useState } from 'react';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useLocale, useTranslations } from 'next-intl';
import { CheckCircle2, EyeOff, Link2, Loader2, ShieldAlert } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import { cn } from '@/core/utils';
import { useLineCandidates, useMatchLine, useSetLineStatus } from '../hooks/useBank';
import type { LineCandidates, MatchType, StatementLine } from '../types/bank';
import { NOTE_MAX, NOTE_MIN, lineActions, matchTypesFor } from '../utils/bank';
import { formatDate, formatDateTime, formatMoney } from '../utils/reversement';
import { LineStatusBadge } from './BankBadges';
import { CashLoadError } from './CashLoadError';

interface Choice {
  type: MatchType;
  id: string;
}

interface CandidateView {
  id: string;
  title: string;
  subtitle: string;
  amount: number;
}

/** Uniform rows of the candidates of one type (exported for tests). */
export function candidateRows(type: MatchType, cands: LineCandidates, locale: string): CandidateView[] {
  if (type === 'deposit') {
    return cands.deposit.map((d) => ({
      id: d.id,
      title: d.reference,
      subtitle: [d.entity_code, d.slip_number, formatDate(d.slip_date, locale)].filter(Boolean).join(' · '),
      amount: d.expected_amount,
    }));
  }
  if (type === 'gateway') {
    return cands.gateway.map((g) => ({
      id: g.id,
      title: g.bank_reference || '—',
      subtitle: formatDateTime(g.bank_transaction_date, locale),
      amount: g.amount,
    }));
  }
  return cands.reversement.map((r) => ({
    id: r.id,
    title: r.reference,
    subtitle: [r.beneficiary_entity_code, r.transfer_reference, formatDate(r.value_date, locale)].filter(Boolean).join(' · '),
    amount: r.total_amount,
  }));
}

function Candidates({
  line,
  choice,
  onChoose,
}: {
  line: StatementLine;
  choice: Choice | null;
  onChoose: (c: Choice) => void;
}) {
  const t = useTranslations('treasury.bankReconciliation');
  const tb = useTranslations('treasury.bank');
  const locale = useLocale();
  const { data, isLoading, error, refetch } = useLineCandidates(line.id);
  const absolute = Math.abs(line.amount);
  if (isLoading) {
    return (
      <div className="flex items-center justify-center p-3">
        <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={tb('common.loading')} />
      </div>
    );
  }
  if (error || !data) return <CashLoadError error={error} onRetry={() => refetch()} />;
  const types = matchTypesFor(line);
  const total = types.reduce((n, type) => n + data[type].length, 0);
  if (total === 0) return <p className="rounded-md border p-3 text-center text-xs text-muted-foreground">{t('panel.noCandidates')}</p>;
  return (
    <div className="space-y-2" role="radiogroup" aria-label={t('panel.candidates')}>
      {types.map((type) => {
        const rows = candidateRows(type, data, locale);
        if (rows.length === 0) return null;
        return (
          <div key={type} className="space-y-1">
            <p className="text-[11px] font-semibold text-muted-foreground">{t(`matchType.${type}`)}</p>
            <ul className="space-y-1">
              {rows.map((r) => {
                const active = choice?.type === type && choice.id === r.id;
                const exact = r.amount === absolute;
                return (
                  <li key={r.id}>
                    <button
                      type="button"
                      role="radio"
                      aria-checked={active}
                      onClick={() => onChoose({ type, id: r.id })}
                      className={cn(
                        'flex w-full items-center justify-between gap-2 rounded-md border px-2 py-1.5 text-left text-xs',
                        active ? 'border-primary bg-primary text-primary-foreground' : 'hover:bg-muted',
                      )}
                    >
                      <span className="min-w-0">
                        <span className="block truncate font-medium">{r.title}</span>
                        <span className={cn('block truncate text-[11px]', !active && 'text-muted-foreground')}>{r.subtitle || '—'}</span>
                      </span>
                      <span className="whitespace-nowrap text-right tabular-nums">
                        {formatMoney(r.amount, locale, line.currency)}
                        <span className={cn('block text-[10px]', !active && (exact ? 'text-success-subtle-foreground' : 'text-destructive'))}>
                          {exact ? t('panel.sameAmount') : t('panel.otherAmount')}
                        </span>
                      </span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </div>
        );
      })}
    </div>
  );
}

type Action = 'match' | 'ignore' | 'dispute';

export function StatementLinePanel({ line, onDone }: { line: StatementLine; onDone: () => void }) {
  const t = useTranslations('treasury.bankReconciliation');
  const locale = useLocale();
  const actions = lineActions(line);
  const [choice, setChoice] = useState<Choice | null>(null);
  const match = useMatchLine();
  const setStatus = useSetLineStatus();
  const msg = useCallback((min: number) => t('panel.noteMin', { min }), [t]);
  const schema = useMemo(() => z.object({ note: z.string().trim().min(NOTE_MIN, msg(NOTE_MIN)).max(NOTE_MAX) }), [msg]);
  const form = useForm<{ note: string }>({ resolver: zodResolver(schema), defaultValues: { note: '' } });
  const pending = match.isPending || setStatus.isPending;

  const run = (action: Action) =>
    form.handleSubmit(({ note }) => {
      const text = note.trim();
      if (action === 'match') {
        if (!choice) return;
        match.mutate({ lineId: line.id, input: { match_type: choice.type, target_id: choice.id, note: text } }, { onSuccess: onDone });
      } else {
        setStatus.mutate(
          { lineId: line.id, input: { status: action === 'ignore' ? 'ignored' : 'disputed', note: text } },
          { onSuccess: onDone },
        );
      }
    })();

  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-3" data-testid="line-panel">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <span className={cn('text-xl font-semibold tabular-nums', line.amount < 0 && 'text-destructive')}>
          {formatMoney(line.amount, locale, line.currency)}
        </span>
        <LineStatusBadge status={line.match_status} />
      </div>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
        <dt className="text-muted-foreground">{t('panel.valueDate')}</dt>
        <dd>{formatDate(line.value_date, locale)}</dd>
        <dt className="text-muted-foreground">{t('panel.account')}</dt>
        <dd>{`${line.bank_code} · ${line.entity_code}`}</dd>
        <dt className="text-muted-foreground">{t('panel.references')}</dt>
        <dd className="break-words">{[line.bank_reference, line.customer_reference].filter(Boolean).join(' · ') || '—'}</dd>
        <dt className="text-muted-foreground">{t('panel.description')}</dt>
        <dd className="break-words">{line.description || '—'}</dd>
        {line.matched_at && (
          <>
            <dt className="text-muted-foreground">{t('panel.decidedBy')}</dt>
            <dd>
              {line.matched_by_name || t('panel.automatic')} · {formatDateTime(line.matched_at, locale)}
              {line.match_type && ` · ${t(`matchType.${line.match_type}`)}`}
            </dd>
          </>
        )}
      </dl>
      {line.note && <p className="rounded bg-muted p-2 text-[11px]">{line.note}</p>}

      {actions.length === 0 ? (
        <p className="text-xs text-muted-foreground">{t('panel.noAction')}</p>
      ) : (
        <Form {...form}>
          <form className="space-y-3" onSubmit={(e) => e.preventDefault()}>
            {actions.includes('match') && <Candidates line={line} choice={choice} onChoose={setChoice} />}
            <FormField
              control={form.control}
              name="note"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('panel.note')}</FormLabel>
                  <FormDescription>{t('panel.noteHint', { min: NOTE_MIN })}</FormDescription>
                  <FormControl>
                    <Textarea rows={2} maxLength={NOTE_MAX} {...field} />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />
            <div className="flex flex-wrap gap-2">
              {actions.includes('match') && (
                <Button type="button" size="sm" disabled={pending || !choice} onClick={() => run('match')}>
                  {match.isPending ? <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden /> : <Link2 className="mr-1 h-4 w-4" aria-hidden />}
                  {t('actions.match')}
                </Button>
              )}
              {actions.includes('ignore') && (
                <Button type="button" size="sm" variant="outline" disabled={pending} onClick={() => run('ignore')}>
                  <EyeOff className="mr-1 h-4 w-4" aria-hidden />
                  {t('actions.ignore')}
                </Button>
              )}
              {actions.includes('dispute') && (
                <Button type="button" size="sm" variant="destructive" disabled={pending} onClick={() => run('dispute')}>
                  <ShieldAlert className="mr-1 h-4 w-4" aria-hidden />
                  {t('actions.dispute')}
                </Button>
              )}
            </div>
            {actions.includes('match') && !choice && (
              <p className="flex items-center gap-1 text-[11px] text-muted-foreground">
                <CheckCircle2 className="h-3 w-3" aria-hidden /> {t('panel.chooseCandidate')}
              </p>
            )}
          </form>
        </Form>
      )}
    </div>
  );
}
