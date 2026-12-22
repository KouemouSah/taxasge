/**
 * Decision dialogs of a bank deposit (F4):
 *  - send: bank slip number, slip date (day before preparation … today) and
 *    the scan (PDF / PNG / JPEG, 5 MB — pre-checked here, sniffed by the API);
 *  - confirm (manual, third person): amount credited by the bank + note;
 *  - resolve (discrepancy accepted) and cancel: written justification.
 * Every note is ≥ 10 characters and kept in the history.
 */

'use client';

import { useCallback, useMemo } from 'react';
import { useForm, type Control, type FieldValues, type Path } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useLocale, useTranslations } from 'next-intl';
import { Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import { useCancelDeposit, useConfirmDeposit, useResolveDeposit, useSendDeposit } from '../hooks/useBank';
import type { DepositDetail } from '../types/bank';
import {
  MAX_SLIP_BYTES,
  NOTE_MAX,
  NOTE_MIN,
  SLIP_ACCEPT,
  SLIP_NUMBER_MAX,
  SLIP_NUMBER_MIN,
  slipDateBounds,
  slipDateValid,
  slipFileError,
} from '../utils/bank';
import { formatMoney } from '../utils/reversement';

export type DepositDialogKind = 'send' | 'confirm' | 'resolve' | 'cancel';

type Deposit = Pick<
  DepositDetail,
  'id' | 'reference' | 'expected_amount' | 'confirmed_amount' | 'currency' | 'entity_name' | 'prepared_at'
>;

type Msg = (key: string, values?: Record<string, string | number>) => string;

const noteField = (msg: Msg) =>
  z.string().trim().min(NOTE_MIN, msg('dialogs.noteMin', { min: NOTE_MIN })).max(NOTE_MAX);

/** zod schema of the send form (exported for tests). */
export function sendSchema(preparedAt: string, msg: Msg) {
  return z.object({
    slip_number: z
      .string()
      .trim()
      .min(SLIP_NUMBER_MIN, msg('dialogs.send.numberMin', { min: SLIP_NUMBER_MIN }))
      .max(SLIP_NUMBER_MAX),
    slip_date: z.string().refine((v) => slipDateValid(v, preparedAt), { message: msg('errors.codes.INVALID_SLIP_DATE') }),
    slip: z.custom<File | null>().superRefine((file, ctx) => {
      const err = slipFileError(file ?? null);
      if (err) ctx.addIssue({ code: z.ZodIssueCode.custom, message: msg(`errors.codes.${err}`) });
    }),
  });
}

/** zod schema of the manual confirmation (exported for tests). */
export function confirmSchema(msg: Msg) {
  return z.object({
    amount: z
      .string()
      .trim()
      .refine((v) => /^\d+(\.\d{1,2})?$/.test(v) && Number(v) > 0, { message: msg('errors.codes.INVALID_AMOUNT') }),
    note: noteField(msg),
  });
}

export function noteSchema(msg: Msg) {
  return z.object({ note: noteField(msg) });
}

function useMsg(): Msg {
  const t = useTranslations('treasury.deposits');
  const tb = useTranslations('treasury.bank');
  return useCallback<Msg>((key, values) => (key.startsWith('errors.') ? tb(key, values) : t(key, values)), [t, tb]);
}

function Footer({ pending, submitKey, destructive, onClose }: { pending: boolean; submitKey: string; destructive?: boolean; onClose: () => void }) {
  const t = useTranslations('treasury.deposits');
  const tb = useTranslations('treasury.bank');
  return (
    <DialogFooter>
      <Button type="button" variant="outline" onClick={onClose}>
        {tb('common.cancel')}
      </Button>
      <Button type="submit" variant={destructive ? 'destructive' : 'default'} disabled={pending}>
        {pending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
        {t(submitKey)}
      </Button>
    </DialogFooter>
  );
}

function Header({ kind, deposit }: { kind: DepositDialogKind; deposit: Deposit }) {
  const t = useTranslations('treasury.deposits');
  const locale = useLocale();
  return (
    <DialogHeader>
      <DialogTitle>{t(`dialogs.${kind}.title`)}</DialogTitle>
      <DialogDescription>
        {t(`dialogs.${kind}.description`, {
          reference: deposit.reference,
          entity: deposit.entity_name,
          amount: formatMoney(deposit.expected_amount, locale, deposit.currency),
          confirmed: formatMoney(deposit.confirmed_amount, locale, deposit.currency),
        })}
      </DialogDescription>
    </DialogHeader>
  );
}

export function DepositSendDialog({ deposit, onClose }: { deposit: Deposit; onClose: () => void }) {
  const t = useTranslations('treasury.deposits');
  const msg = useMsg();
  const send = useSendDeposit();
  const bounds = useMemo(() => slipDateBounds(deposit.prepared_at), [deposit.prepared_at]);
  const schema = useMemo(() => sendSchema(deposit.prepared_at, msg), [deposit.prepared_at, msg]);
  type Values = z.infer<typeof schema>;
  const form = useForm<Values>({
    resolver: zodResolver(schema),
    defaultValues: { slip_number: '', slip_date: bounds.max, slip: null },
  });
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-lg">
        <Header kind="send" deposit={deposit} />
        <Form {...form}>
          <form
            className="space-y-3"
            onSubmit={form.handleSubmit((v) =>
              send.mutate(
                { id: deposit.id, input: { slip_number: v.slip_number.trim(), slip_date: v.slip_date, slip: v.slip as File } },
                { onSuccess: onClose },
              ),
            )}
          >
            <div className="grid gap-3 sm:grid-cols-2">
              <FormField
                control={form.control}
                name="slip_number"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('dialogs.send.number')}</FormLabel>
                    <FormControl>
                      <Input autoComplete="off" maxLength={SLIP_NUMBER_MAX} {...field} />
                    </FormControl>
                    <FormMessage />
                  </FormItem>
                )}
              />
              <FormField
                control={form.control}
                name="slip_date"
                render={({ field }) => (
                  <FormItem>
                    <FormLabel>{t('dialogs.send.date')}</FormLabel>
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
              name="slip"
              render={({ field: { onChange, onBlur, name, ref } }) => (
                <FormItem>
                  <FormLabel>{t('dialogs.send.scan')}</FormLabel>
                  <FormDescription>{t('dialogs.send.scanHint', { max: MAX_SLIP_BYTES / (1024 * 1024) })}</FormDescription>
                  <FormControl>
                    <Input
                      type="file"
                      accept={SLIP_ACCEPT}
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
            <Footer pending={send.isPending} submitKey="dialogs.send.submit" onClose={onClose} />
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}

export function DepositConfirmDialog({ deposit, onClose }: { deposit: Deposit; onClose: () => void }) {
  const t = useTranslations('treasury.deposits');
  const msg = useMsg();
  const confirm = useConfirmDeposit();
  const schema = useMemo(() => confirmSchema(msg), [msg]);
  type Values = z.infer<typeof schema>;
  const form = useForm<Values>({ resolver: zodResolver(schema), defaultValues: { amount: '', note: '' } });
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-md">
        <Header kind="confirm" deposit={deposit} />
        <Form {...form}>
          <form
            className="space-y-3"
            onSubmit={form.handleSubmit((v) =>
              confirm.mutate({ id: deposit.id, amount: Number(v.amount), note: v.note.trim() }, { onSuccess: onClose }),
            )}
          >
            <FormField
              control={form.control}
              name="amount"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('dialogs.confirm.amount')}</FormLabel>
                  <FormDescription>{t('dialogs.confirm.amountHint')}</FormDescription>
                  <FormControl>
                    <Input inputMode="decimal" autoComplete="off" {...field} />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />
            <NoteField control={form.control} label={t('dialogs.confirm.label')} />
            <Footer pending={confirm.isPending} submitKey="dialogs.confirm.submit" onClose={onClose} />
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}

function NoteField<T extends FieldValues>({ control, label }: { control: Control<T>; label: string }) {
  const t = useTranslations('treasury.deposits');
  return (
    <FormField
      control={control}
      name={'note' as Path<T>}
      render={({ field }) => (
        <FormItem>
          <FormLabel>{label}</FormLabel>
          <FormDescription>{t('dialogs.noteHint', { min: NOTE_MIN })}</FormDescription>
          <FormControl>
            <Textarea rows={3} maxLength={NOTE_MAX} {...field} />
          </FormControl>
          <FormMessage />
        </FormItem>
      )}
    />
  );
}

export function DepositNoteDialog({ kind, deposit, onClose }: { kind: 'resolve' | 'cancel'; deposit: Deposit; onClose: () => void }) {
  const t = useTranslations('treasury.deposits');
  const msg = useMsg();
  const resolve = useResolveDeposit();
  const cancel = useCancelDeposit();
  const mutation = kind === 'resolve' ? resolve : cancel;
  const schema = useMemo(() => noteSchema(msg), [msg]);
  const form = useForm<{ note: string }>({ resolver: zodResolver(schema), defaultValues: { note: '' } });
  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="sm:max-w-md">
        <Header kind={kind} deposit={deposit} />
        <Form {...form}>
          <form
            className="space-y-3"
            onSubmit={form.handleSubmit((v) => mutation.mutate({ id: deposit.id, note: v.note.trim() }, { onSuccess: onClose }))}
          >
            <NoteField control={form.control} label={t(`dialogs.${kind}.label`)} />
            <Footer pending={mutation.isPending} submitKey={`dialogs.${kind}.submit`} destructive={kind === 'cancel'} onClose={onClose} />
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}

export function DepositActionDialog({ kind, deposit, onClose }: { kind: DepositDialogKind; deposit: Deposit; onClose: () => void }) {
  if (kind === 'send') return <DepositSendDialog deposit={deposit} onClose={onClose} />;
  if (kind === 'confirm') return <DepositConfirmDialog deposit={deposit} onClose={onClose} />;
  return <DepositNoteDialog kind={kind} deposit={deposit} onClose={onClose} />;
}
