/**
 * Prepare a bank deposit from the booked sessions of ONE entity: the
 * sessions to carry (all selected by default), the destination collection
 * account of that entity (TESORO's when it has none — chosen by the API), the
 * agent of the entity who carries the cash (the preparer by default) and an
 * optional note. MOCK accounts refused by the API are shown disabled.
 */

'use client';

import { useEffect, useMemo } from 'react';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useLocale, useTranslations } from 'next-intl';
import { AlertTriangle, Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Textarea } from '@/components/ui/textarea';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import { useCreateDeposit, useDepositAccounts, useDepositCarriers } from '../hooks/useBank';
import { MAX_SESSIONS, NOTES_MAX, SELF_CARRIER, carriedByPayload, defaultAccountId, selectionTotal, toggleSession, type EntitySessions } from '../utils/bank';
import { formatDate, formatMoney, isMockAccount } from '../utils/reversement';

/** zod schema of the preparation form (exported for tests). */
export function prepareSchema(msg: (key: string, values?: Record<string, string | number>) => string) {
  return z.object({
    session_ids: z.array(z.string()).min(1, msg('prepare.noSession')).max(MAX_SESSIONS, msg('errors.codes.TOO_MANY_SESSIONS')),
    destination_account_id: z.string().min(1, msg('prepare.noAccountSelected')),
    carried_by: z.string(),
    notes: z.string().trim().max(NOTES_MAX),
  });
}

export function DepositPrepareDialog({
  group,
  onClose,
  onCreated,
}: {
  group: EntitySessions;
  onClose: () => void;
  onCreated: (id: string) => void;
}) {
  const t = useTranslations('treasury.deposits');
  const tb = useTranslations('treasury.bank');
  const tc = useTranslations('treasuryCash');
  const locale = useLocale();
  const create = useCreateDeposit(onCreated);
  const accounts = useDepositAccounts(group.entity_code);
  const carriers = useDepositCarriers(group.entity_code);
  const schema = useMemo(() => prepareSchema((k, v) => (k.startsWith('errors.') ? tb(k, v) : t(k, v))), [t, tb]);
  type Values = z.infer<typeof schema>;
  const form = useForm<Values>({
    resolver: zodResolver(schema),
    defaultValues: {
      session_ids: group.sessions.slice(0, MAX_SESSIONS).map((s) => s.id),
      destination_account_id: '',
      carried_by: SELF_CARRIER,
      notes: '',
    },
  });

  // Pre-select the usable primary account once the accounts are loaded.
  const accountList = accounts.data;
  useEffect(() => {
    if (accountList && !form.getValues('destination_account_id')) {
      const id = defaultAccountId(accountList);
      if (id) form.setValue('destination_account_id', id);
    }
  }, [accountList, form]);

  const selected = form.watch('session_ids');
  const total = selectionTotal(group, selected);
  const allSelected = selected.length === group.sessions.length;

  return (
    <Dialog open onOpenChange={(open) => !open && onClose()}>
      <DialogContent className="flex max-h-[90vh] flex-col sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{t('prepare.title', { entity: group.entity_code })}</DialogTitle>
          <DialogDescription>{t('prepare.description')}</DialogDescription>
        </DialogHeader>
        <Form {...form}>
          <form
            className="flex min-h-0 flex-1 flex-col gap-3"
            onSubmit={form.handleSubmit((v) =>
              create.mutate(
                {
                  session_ids: v.session_ids,
                  destination_account_id: v.destination_account_id,
                  carried_by: carriedByPayload(v.carried_by),
                  notes: v.notes.trim() || null,
                },
                { onSuccess: onClose },
              ),
            )}
          >
            <FormField
              control={form.control}
              name="session_ids"
              render={({ field }) => (
                <FormItem className="flex min-h-0 flex-1 flex-col">
                  <div className="flex items-center justify-between gap-2">
                    <FormLabel>{t('prepare.sessions', { n: selected.length, total: group.sessions.length })}</FormLabel>
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      onClick={() => field.onChange(allSelected ? [] : group.sessions.slice(0, MAX_SESSIONS).map((s) => s.id))}
                    >
                      {allSelected ? t('prepare.selectNone') : t('prepare.selectAll')}
                    </Button>
                  </div>
                  <ul className="min-h-0 flex-1 overflow-auto rounded-md border" data-testid="prepare-sessions">
                    {group.sessions.map((s) => {
                      const id = `dep-session-${s.id}`;
                      return (
                        <li key={s.id} className="flex items-center gap-2 border-b px-2 py-1.5 text-xs last:border-b-0">
                          <Checkbox
                            id={id}
                            checked={field.value.includes(s.id)}
                            onCheckedChange={() => field.onChange(toggleSession(group, field.value, s.id))}
                            className="h-5 w-5"
                          />
                          <label htmlFor={id} className="flex min-w-0 flex-1 cursor-pointer items-center justify-between gap-2">
                            <span className="min-w-0">
                              <span className="font-medium">{s.session_number}</span>
                              <span className="ml-1 text-muted-foreground">
                                {tc(`kind.${s.kind}`)} · {formatDate(s.business_date, locale)} · {s.agent_name || '—'}
                              </span>
                              {(s.is_historical || !s.counted) && (
                                <span className="ml-1 rounded bg-warning-subtle px-1 text-[10px] text-warning-subtle-foreground">
                                  {t('prepare.notCounted')}
                                </span>
                              )}
                            </span>
                            <span className="whitespace-nowrap tabular-nums">{formatMoney(s.amount, locale)}</span>
                          </label>
                        </li>
                      );
                    })}
                  </ul>
                  <FormMessage />
                </FormItem>
              )}
            />
            <p className="flex items-baseline justify-between text-sm">
              <span className="text-muted-foreground">{t('prepare.total')}</span>
              <span className="font-semibold tabular-nums" data-testid="prepare-total">
                {formatMoney(total, locale)}
              </span>
            </p>
            <FormField
              control={form.control}
              name="destination_account_id"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('prepare.account')}</FormLabel>
                  <Select value={field.value} onValueChange={field.onChange} disabled={accounts.isLoading}>
                    <FormControl>
                      <SelectTrigger>
                        <SelectValue placeholder={accounts.isLoading ? tb('common.loading') : t('prepare.accountPlaceholder')} />
                      </SelectTrigger>
                    </FormControl>
                    <SelectContent>
                      {(accounts.data ?? []).map((a) => (
                        <SelectItem key={a.id} value={a.id} disabled={!a.usable} data-testid={`account-${a.id}`}>
                          {`${a.bank_code} · ${a.label} · ${a.account_masked ?? '—'}`}
                          {a.entity_code !== group.entity_code ? ` (${a.entity_code})` : ''}
                          {isMockAccount(a.account_masked, a.is_mock) ? ` — ${tb('account.mock')}` : ''}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {accounts.error ? (
                    <p className="text-xs text-destructive">{t('prepare.accountsError')}</p>
                  ) : accounts.data && accounts.data.length === 0 ? (
                    <FormDescription>{t('prepare.noAccounts')}</FormDescription>
                  ) : accounts.data && accounts.data.some((a) => !a.usable) ? (
                    <p className="flex items-center gap-1 text-xs text-destructive" role="note">
                      <AlertTriangle className="h-3.5 w-3.5" aria-hidden /> {t('prepare.mockRefused')}
                    </p>
                  ) : accounts.data && accounts.data.some((a) => a.entity_code !== group.entity_code) ? (
                    <FormDescription>{t('prepare.treasuryAccount')}</FormDescription>
                  ) : null}
                  <FormMessage />
                </FormItem>
              )}
            />
            <FormField
              control={form.control}
              name="carried_by"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('prepare.carrier')}</FormLabel>
                  <Select value={field.value} onValueChange={field.onChange} disabled={carriers.isLoading}>
                    <FormControl>
                      <SelectTrigger data-testid="prepare-carrier">
                        <SelectValue />
                      </SelectTrigger>
                    </FormControl>
                    <SelectContent>
                      <SelectItem value={SELF_CARRIER}>{t('prepare.carrierSelf')}</SelectItem>
                      {(carriers.data ?? []).map((c) => (
                        <SelectItem key={c.id} value={c.id}>
                          {c.full_name ?? c.id}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                  {carriers.error ? (
                    <p className="text-xs text-destructive">{t('prepare.carriersError')}</p>
                  ) : (
                    <FormDescription>{t('prepare.carrierHint')}</FormDescription>
                  )}
                  <FormMessage />
                </FormItem>
              )}
            />
            <FormField
              control={form.control}
              name="notes"
              render={({ field }) => (
                <FormItem>
                  <FormLabel>{t('prepare.notes')}</FormLabel>
                  <FormControl>
                    <Textarea rows={2} maxLength={NOTES_MAX} {...field} />
                  </FormControl>
                  <FormMessage />
                </FormItem>
              )}
            />
            <DialogFooter>
              <Button type="button" variant="outline" onClick={onClose}>
                {tb('common.cancel')}
              </Button>
              <Button type="submit" disabled={create.isPending}>
                {create.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
                {t('prepare.submit')}
              </Button>
            </DialogFooter>
          </form>
        </Form>
      </DialogContent>
    </Dialog>
  );
}
