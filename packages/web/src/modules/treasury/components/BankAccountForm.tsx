/**
 * New entity bank account (F2). Numbers are stored server side and only
 * ever shown masked afterwards. A 'MOCK-' number marks a placeholder: the
 * API refuses it in production and never prints it on citizen documents.
 */

'use client';

import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useTranslations } from 'next-intl';
import { Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Checkbox } from '@/components/ui/checkbox';
import { SafeSelect } from '@/components/ui/safe-select';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import type { AccountCreateInput, BankCode, EntityCoverage } from '../types/collection';
import { isMockNumber } from '../utils/collection';

interface BankAccountFormProps {
  entities: EntityCoverage[];
  banks: BankCode[];
  production: boolean;
  pending: boolean;
  onSubmit: (input: AccountCreateInput) => void;
}

const FLAGS = ['accepts_collection', 'accepts_reversement', 'is_primary_collection', 'is_primary_reversement'] as const;

export function BankAccountForm({ entities, banks, production, pending, onSubmit }: BankAccountFormProps) {
  const t = useTranslations('treasuryCollection');
  const schema = z
    .object({
      entity_code: z.string().min(2, t('form.required')),
      bank_code: z.string().min(2, t('form.required')),
      label: z.string().trim().min(3, t('form.labelMin')).max(150),
      account_number: z
        .string()
        .trim()
        .min(4, t('form.numberMin'))
        .max(64)
        .regex(/^[A-Za-z0-9 .\-/]+$/, t('form.numberChars'))
        .refine((v) => !(production && isMockNumber(v)), t('errors.codes.MOCK_FORBIDDEN_IN_PRODUCTION')),
      iban: z.string().trim().max(64).regex(/^[A-Za-z0-9 ]*$/, t('form.numberChars')),
      accepts_collection: z.boolean(),
      accepts_reversement: z.boolean(),
      is_primary_collection: z.boolean(),
      is_primary_reversement: z.boolean(),
    })
    .refine((v) => v.accepts_collection || v.accepts_reversement, {
      message: t('errors.codes.PURPOSE_REQUIRED'),
      path: ['accepts_collection'],
    })
    .refine((v) => !v.is_primary_collection || v.accepts_collection, {
      message: t('errors.codes.PRIMARY_NEEDS_ACTIVE_PURPOSE'),
      path: ['is_primary_collection'],
    })
    .refine((v) => !v.is_primary_reversement || v.accepts_reversement, {
      message: t('errors.codes.PRIMARY_NEEDS_ACTIVE_PURPOSE'),
      path: ['is_primary_reversement'],
    });
  type Values = z.infer<typeof schema>;
  const form = useForm<z.input<typeof schema>, unknown, z.output<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: {
      entity_code: '',
      bank_code: '',
      label: '',
      account_number: '',
      iban: '',
      accepts_collection: true,
      accepts_reversement: false,
      is_primary_collection: false,
      is_primary_reversement: false,
    },
  });

  const submit = (v: Values) =>
    onSubmit({
      ...v,
      bank_code: v.bank_code as BankCode,
      iban: v.iban || null,
      is_active: true,
    });

  return (
    <Form {...form}>
      <form className="grid grid-cols-2 gap-3" onSubmit={form.handleSubmit(submit)}>
        <FormField
          control={form.control}
          name="entity_code"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('form.entity')}</FormLabel>
              <FormControl>
                <SafeSelect
                  value={field.value}
                  onValueChange={field.onChange}
                  placeholder={t('form.choose')}
                  emptyMessage={t('form.noEntity')}
                  items={entities.map((e) => ({ value: e.entity_code, label: e.entity_name }))}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name="bank_code"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('form.bank')}</FormLabel>
              <FormControl>
                <SafeSelect
                  value={field.value}
                  onValueChange={field.onChange}
                  placeholder={t('form.choose')}
                  items={banks.map((b) => ({ value: b, label: t(`banks.${b}`) }))}
                />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name="label"
          render={({ field }) => (
            <FormItem className="col-span-2">
              <FormLabel className="text-xs">{t('form.label')}</FormLabel>
              <FormControl>
                <Input maxLength={150} {...field} />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name="account_number"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('form.accountNumber')}</FormLabel>
              <FormDescription className="text-[11px]">{t('form.accountNumberHint')}</FormDescription>
              <FormControl>
                <Input autoComplete="off" maxLength={64} {...field} />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <FormField
          control={form.control}
          name="iban"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('form.iban')}</FormLabel>
              <FormDescription className="text-[11px]">{t('form.optional')}</FormDescription>
              <FormControl>
                <Input autoComplete="off" maxLength={64} {...field} />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        {FLAGS.map((flag) => (
          <FormField
            key={flag}
            control={form.control}
            name={flag}
            render={({ field }) => (
              <FormItem className="flex flex-row items-center gap-2 space-y-0">
                <FormControl>
                  <Checkbox checked={field.value} onCheckedChange={(v) => field.onChange(v === true)} />
                </FormControl>
                <FormLabel className="text-xs font-normal">{t(`form.${flag}`)}</FormLabel>
                <FormMessage />
              </FormItem>
            )}
          />
        ))}
        <div className="col-span-2 flex justify-end">
          <Button type="submit" size="sm" disabled={pending}>
            {pending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
            {t('form.create')}
          </Button>
        </div>
      </form>
    </Form>
  );
}
