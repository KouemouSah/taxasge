/**
 * Supervisor count / recount of a remitted drawer (phase E): billetage grid
 * (+ checks for a counter drawer that holds some — cheques are no longer
 * accepted since 2026-12-21) and an optional note. Booked when the
 * count matches the expected amount, else the drawer goes to discrepancy.
 */

'use client';

import { useEffect, useRef, useState } from 'react';
import { useForm } from 'react-hook-form';
import { useTranslations } from 'next-intl';
import { Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel } from '@/components/ui/form';
import { useCashSupervisorActions } from '../hooks/useCash';
import type { CashDenominations, CashSessionDetail } from '../types/cash';
import { emptyBilletage, expectsChecks } from '../utils/cash';
import { CashBilletageGrid, type CashTender } from './CashBilletageGrid';

const emptyTender = (): CashTender => ({ billetage: emptyBilletage(), checkCount: 0, checkTotal: 0 });

export function CashCountForm({ detail, denominations }: { detail: CashSessionDetail; denominations: CashDenominations }) {
  const t = useTranslations('treasuryCash');
  const { count } = useCashSupervisorActions();
  const [tender, setTender] = useState<CashTender>(emptyTender);
  const key = useRef<string>(crypto.randomUUID());
  const form = useForm<{ note: string }>({ defaultValues: { note: '' } });

  useEffect(() => {
    setTender(emptyTender());
    form.reset({ note: '' });
    key.current = crypto.randomUUID();
  }, [detail.id, form]);

  return (
    <Form {...form}>
      <form
        className="space-y-3"
        onSubmit={form.handleSubmit((v) =>
          count.mutate(
            {
              sessionId: detail.id,
              input: {
                billetage: tender.billetage,
                check_count: tender.checkCount,
                check_total: tender.checkTotal,
                justification: v.note.trim(),
              },
              key: key.current,
            },
            {
              onSettled: () => {
                key.current = crypto.randomUUID();
              },
            },
          ),
        )}
      >
        <h3 className="text-xs font-semibold text-muted-foreground">
          {t(detail.status === 'discrepancy' ? 'supervisor.recount' : 'supervisor.count')}
        </h3>
        <CashBilletageGrid
          denominations={denominations}
          value={tender}
          onChange={setTender}
          expectedCash={detail.expected_cash_total}
          expectedCheck={detail.expected_check}
          expectedCheckCount={detail.check_count}
          allowChecks={expectsChecks(detail)}
          disabled={count.isPending}
        />
        <FormField
          control={form.control}
          name="note"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('supervisor.countNote')}</FormLabel>
              <FormControl>
                <Textarea rows={2} maxLength={2000} {...field} />
              </FormControl>
              <FormDescription className="text-[11px]">{t('supervisor.segregation')}</FormDescription>
            </FormItem>
          )}
        />
        <Button type="submit" disabled={count.isPending}>
          {count.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
          {t('supervisor.submitCount')}
        </Button>
      </form>
    </Form>
  );
}
