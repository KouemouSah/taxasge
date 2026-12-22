/**
 * Prepare a draft batch for one (debtor, beneficiary) pair over a closed
 * period — the whole previous month by default.
 */

'use client';

import { useMemo } from 'react';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useLocale, useTranslations } from 'next-intl';
import { Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Form, FormControl, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import { useCreateReversementBatch } from '../hooks/useReversements';
import type { ReversementPendingItem } from '../types/reversement';
import { formatMoney, periodError, previousMonth } from '../utils/reversement';

export function ReversementCreateDialog({
  pair,
  onClose,
  onCreated,
}: {
  pair: ReversementPendingItem | null;
  onClose: () => void;
  onCreated: (id: string) => void;
}) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const defaults = useMemo(() => previousMonth(), []);
  const create = useCreateReversementBatch((id) => {
    onClose();
    onCreated(id);
  });

  const schema = z
    .object({
      period_start: z.string().min(1, t('create.required')),
      period_end: z.string().min(1, t('create.required')),
      notes: z.string().trim().max(1000),
    })
    .superRefine((v, ctx) => {
      const err = periodError(v.period_start, v.period_end);
      if (err) ctx.addIssue({ code: z.ZodIssueCode.custom, path: ['period_end'], message: t(`errors.codes.${err}`) });
    });
  const form = useForm<z.input<typeof schema>, unknown, z.output<typeof schema>>({
    resolver: zodResolver(schema),
    // The parent remounts the dialog per pair (key), so defaults are fresh.
    defaultValues: { period_start: defaults.start, period_end: defaults.end, notes: '' },
  });

  return (
    <Dialog open={!!pair} onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t('create.title')}</DialogTitle>
          {pair && (
            <DialogDescription>
              {t('create.description', {
                beneficiary: pair.beneficiary_name,
                debtor: pair.debtor_entity_code,
                amount: formatMoney(pair.net, locale),
              })}
            </DialogDescription>
          )}
        </DialogHeader>
        {pair && (
          <Form {...form}>
            <form
              className="space-y-3"
              onSubmit={form.handleSubmit((v) =>
                create.mutate({
                  debtor_entity_code: pair.debtor_entity_code,
                  beneficiary_entity_code: pair.beneficiary_entity_code,
                  period_start: v.period_start,
                  period_end: v.period_end,
                  notes: v.notes.trim() || null,
                }),
              )}
            >
              <div className="grid grid-cols-2 gap-3">
                <FormField
                  control={form.control}
                  name="period_start"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>{t('create.periodStart')}</FormLabel>
                      <FormControl>
                        <Input type="date" {...field} />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
                <FormField
                  control={form.control}
                  name="period_end"
                  render={({ field }) => (
                    <FormItem>
                      <FormLabel>{t('create.periodEnd')}</FormLabel>
                      <FormControl>
                        <Input type="date" {...field} />
                      </FormControl>
                      <FormMessage />
                    </FormItem>
                  )}
                />
              </div>
              <p className="text-xs text-muted-foreground">{t('create.hint')}</p>
              <FormField
                control={form.control}
                name="notes"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('create.notes')}</FormLabel>
                    <FormControl>
                      <Textarea rows={2} maxLength={1000} {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <DialogFooter>
                <Button type="button" variant="outline" onClick={onClose}>
                  {t('common.cancel')}
                </Button>
                <Button type="submit" disabled={create.isPending}>
                  {create.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
                  {t('create.submit')}
                </Button>
              </DialogFooter>
            </form>
          </Form>
        )}
      </DialogContent>
    </Dialog>
  );
}
