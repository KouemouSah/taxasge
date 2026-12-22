/**
 * Record the execution of an approved batch: bank transfer reference, value
 * date, optional source account of the debtor and the mandatory proof
 * (PDF / PNG / JPEG, 5 MB max — pre-checked here, sniffed by the API).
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
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import { useExecuteBatch, useReversementSourceAccounts } from '../hooks/useReversements';
import type { ReversementBatchDetail } from '../types/reversement';
import {
  MAX_PROOF_BYTES,
  PROOF_ACCEPT,
  TRANSFER_REFERENCE_MAX,
  TRANSFER_REFERENCE_MIN,
  formatMoney,
  isMockAccount,
  isoDate,
  proofError,
  valueDateBounds,
  valueDateValid,
} from '../utils/reversement';

const NO_ACCOUNT = 'none';

type Batch = Pick<
  ReversementBatchDetail,
  'id' | 'reference' | 'total_amount' | 'currency' | 'beneficiary_name' | 'period_end' | 'debtor_entity_code'
>;

/** zod schema of the execution form (exported for tests). */
export function executeSchema(periodEnd: string, msg: (key: string, values?: Record<string, string | number>) => string) {
  return z.object({
    transfer_reference: z
      .string()
      .trim()
      .min(TRANSFER_REFERENCE_MIN, msg('execute.referenceMin', { min: TRANSFER_REFERENCE_MIN }))
      .max(TRANSFER_REFERENCE_MAX),
    value_date: z.string().refine((v) => valueDateValid(v, periodEnd), {
      message: msg('errors.codes.INVALID_VALUE_DATE'),
    }),
    source_account_id: z.string(),
    proof: z
      .custom<File | null>()
      .superRefine((file, ctx) => {
        const err = proofError(file ?? null);
        if (err) ctx.addIssue({ code: z.ZodIssueCode.custom, message: msg(`errors.codes.${err}`) });
      }),
  });
}

export function ReversementExecuteDialog({ batch, onClose }: { batch: Batch; onClose: () => void }) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const execute = useExecuteBatch();
  const accounts = useReversementSourceAccounts(batch.debtor_entity_code, true);
  const bounds = useMemo(() => valueDateBounds(batch.period_end), [batch.period_end]);
  const schema = useMemo(() => executeSchema(batch.period_end, (k, v) => t(k, v)), [batch.period_end, t]);
  const form = useForm<z.input<typeof schema>, unknown, z.output<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: {
      transfer_reference: '',
      value_date: valueDateValid(isoDate(new Date()), batch.period_end) ? isoDate(new Date()) : '',
      source_account_id: NO_ACCOUNT,
      proof: null,
    },
  });

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{t('execute.title')}</DialogTitle>
          <DialogDescription>
            {t('execute.description', {
              reference: batch.reference,
              beneficiary: batch.beneficiary_name,
              amount: formatMoney(batch.total_amount, locale, batch.currency),
            })}
          </DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form
            className="space-y-3"
            onSubmit={form.handleSubmit((v) =>
              execute.mutate(
                {
                  id: batch.id,
                  input: {
                    transfer_reference: v.transfer_reference.trim(),
                    value_date: v.value_date,
                    source_account_id: v.source_account_id === NO_ACCOUNT ? null : v.source_account_id,
                    proof: v.proof as File,
                  },
                },
                { onSuccess: onClose },
              ),
            )}
          >
            <div className="grid gap-3 sm:grid-cols-2">
              <FormField
                control={form.control}
                name="transfer_reference"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('execute.reference')}</FormLabel>
                    <FormControl>
                      <Input autoComplete="off" maxLength={TRANSFER_REFERENCE_MAX} {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="value_date"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('execute.valueDate')}</FormLabel>
                    <FormControl>
                      <Input type="date" min={bounds.min} max={bounds.max} {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
            </div>
            <FormField
              control={form.control}
              name="source_account_id"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('execute.sourceAccount')}</FormLabel>
                  <Select value={field.value} onValueChange={field.onChange} disabled={accounts.isLoading}>
                    <FormControl>
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                    </FormControl>
                    <SelectContent>
                      <SelectItem value={NO_ACCOUNT}>{t('execute.noSourceAccount')}</SelectItem>
                      {(accounts.data ?? []).map((a) => (
                        <SelectItem key={a.id} value={a.id}>
                          {`${a.bank_code} · ${a.label} · ${a.account_number_masked}`}
                          {isMockAccount(a.account_number_masked, a.is_mock) ? ` — ${t('account.mock')}` : ''}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {accounts.error ? (
                    <p className="text-xs text-destructive">{t('execute.accountsError')}</p>
                  ) : accounts.data && accounts.data.length === 0 ? (
                    <FormDescription>{t('execute.noAccounts')}</FormDescription>
                  ) : null}
                  <FormMessage />
                </FormItem>
              )}
            />
            <FormField
              control={form.control}
              name="proof"
              render={({ field: { onChange, onBlur, name, ref } }) => (
                <FormItem>
                  <FormLabel>{t('execute.proof')}</FormLabel>
                  <FormDescription>{t('execute.proofHint', { max: MAX_PROOF_BYTES / (1024 * 1024) })}</FormDescription>
                  <FormControl>
                    <Input
                      type="file"
                      accept={PROOF_ACCEPT}
                      name={name}
                      ref={ref}
                      onBlur={onBlur}
                      onChange={(e) => onChange(e.target.files?.[0] ?? null)}
                    />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />
            <DialogFooter>
              <Button type="button" variant="outline" onClick={onClose}>
                {t('common.cancel')}
              </Button>
              <Button type="submit" disabled={execute.isPending}>
                {execute.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
                {t('execute.submit')}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}
