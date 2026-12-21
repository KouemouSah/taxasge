/**
 * Decision dialogs of a reversement batch: return / cancel (written reason
 * ≥ 10 characters), confirmation of receipt (optional note) and the
 * explicit confirmation of submit / approve.
 */

'use client';

import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useLocale, useTranslations } from 'next-intl';
import { Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import { useCancelBatch, useConfirmBatch, useReturnBatch, useSimpleBatchAction } from '../hooks/useReversements';
import type { ReversementBatchDetail } from '../types/reversement';
import { REASON_MAX, REASON_MIN, formatMoney } from '../utils/reversement';

export type DialogKind = 'submit' | 'approve' | 'return' | 'cancel' | 'confirm';

type Batch = Pick<ReversementBatchDetail, 'id' | 'reference' | 'total_amount' | 'currency' | 'beneficiary_name'>;

/** zod schema of a mandatory reason (exported for tests). */
export function reasonSchema(messages: { min: string }) {
  return z.object({ text: z.string().trim().min(REASON_MIN, messages.min).max(REASON_MAX) });
}

function TextDialog({
  kind,
  batch,
  onClose,
  required,
  pending,
  onSubmit,
}: {
  kind: 'return' | 'cancel' | 'confirm';
  batch: Batch;
  onClose: () => void;
  required: boolean;
  pending: boolean;
  onSubmit: (text: string) => void;
}) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const schema = required
    ? reasonSchema({ min: t('dialogs.reasonMin', { min: REASON_MIN }) })
    : z.object({ text: z.string().trim().max(REASON_MAX) });
  const form = useForm<{ text: string }>({ resolver: zodResolver(schema), defaultValues: { text: '' } });
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t(`dialogs.${kind}.title`)}</DialogTitle>
          <DialogDescription>
            {t(`dialogs.${kind}.description`, {
              reference: batch.reference,
              beneficiary: batch.beneficiary_name,
              amount: formatMoney(batch.total_amount, locale, batch.currency),
            })}
          </DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form className="space-y-3" onSubmit={form.handleSubmit((v) => onSubmit(v.text.trim()))}>
            <FormField
              control={form.control}
              name="text"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t(`dialogs.${kind}.label`)}</FormLabel>
                  {required && <FormDescription>{t('dialogs.reasonHint', { min: REASON_MIN })}</FormDescription>}
                  <FormControl>
                    <Textarea rows={3} maxLength={REASON_MAX} {...field} />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />
            <DialogFooter>
              <Button type="button" variant="outline" onClick={onClose}>
                {t('common.cancel')}
              </Button>
              <Button type="submit" variant={kind === 'cancel' ? 'destructive' : 'default'} disabled={pending}>
                {pending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
                {t(`dialogs.${kind}.submit`)}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}

function ConfirmStepDialog({ kind, batch, onClose }: { kind: 'submit' | 'approve'; batch: Batch; onClose: () => void }) {
  const t = useTranslations('treasury.reversements');
  const locale = useLocale();
  const action = useSimpleBatchAction(kind);
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-md">
        <DialogHeader>
          <DialogTitle>{t(`dialogs.${kind}.title`)}</DialogTitle>
          <DialogDescription>
            {t(`dialogs.${kind}.description`, {
              reference: batch.reference,
              beneficiary: batch.beneficiary_name,
              amount: formatMoney(batch.total_amount, locale, batch.currency),
            })}
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button type="button" variant="outline" onClick={onClose}>
            {t('common.cancel')}
          </Button>
          <Button type="button" disabled={action.isPending} onClick={() => action.mutate(batch.id, { onSuccess: onClose })}>
            {action.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
            {t(`dialogs.${kind}.submit`)}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

export function ReversementActionDialog({ kind, batch, onClose }: { kind: DialogKind; batch: Batch; onClose: () => void }) {
  const sendBack = useReturnBatch();
  const cancel = useCancelBatch();
  const confirm = useConfirmBatch();
  if (kind === 'submit' || kind === 'approve') return <ConfirmStepDialog kind={kind} batch={batch} onClose={onClose} />;
  if (kind === 'confirm') {
    return (
      <TextDialog
        kind="confirm"
        batch={batch}
        onClose={onClose}
        required={false}
        pending={confirm.isPending}
        onSubmit={(note) => confirm.mutate({ id: batch.id, note: note || null }, { onSuccess: onClose })}
      />
    );
  }
  const mutation = kind === 'return' ? sendBack : cancel;
  return (
    <TextDialog
      kind={kind}
      batch={batch}
      onClose={onClose}
      required
      pending={mutation.isPending}
      onSubmit={(reason) => mutation.mutate({ id: batch.id, reason }, { onSuccess: onClose })}
    />
  );
}
