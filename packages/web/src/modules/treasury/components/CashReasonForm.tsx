/**
 * Justified action on a drawer (phase E): accept a discrepancy (4-eyes) or
 * lift an agent's block. The API requires at least 10 characters; the
 * Form primitive wires the label, hint and error to the field.
 */

'use client';

import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useTranslations } from 'next-intl';
import { Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Textarea } from '@/components/ui/textarea';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';

export const CASH_MIN_REASON = 10;

interface CashReasonFormProps {
  label: string;
  hint: string;
  submitLabel: string;
  pending: boolean;
  destructive?: boolean;
  maxLength?: number;
  onConfirm: (reason: string, reset: () => void) => void;
}

export function CashReasonForm({ label, hint, submitLabel, pending, destructive, maxLength = 2000, onConfirm }: CashReasonFormProps) {
  const t = useTranslations('treasuryCash');
  const schema = z.object({
    reason: z.string().trim().min(CASH_MIN_REASON, t('form.reasonMin', { min: CASH_MIN_REASON })).max(maxLength),
  });
  const form = useForm<z.infer<typeof schema>>({ resolver: zodResolver(schema), defaultValues: { reason: '' } });

  return (
    <Form {...form}>
      <form
        className="space-y-2"
        onSubmit={form.handleSubmit((v) => onConfirm(v.reason.trim(), () => form.reset({ reason: '' })))}
      >
        <FormField
          control={form.control}
          name="reason"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs font-semibold">{label}</FormLabel>
              <FormDescription className="text-[11px]">{hint}</FormDescription>
              <FormControl>
                <Textarea rows={2} maxLength={maxLength} {...field} />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <Button type="submit" size="sm" variant={destructive ? 'destructive' : 'outline'} disabled={pending}>
          {pending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
          {submitLabel}
        </Button>
      </form>
    </Form>
  );
}
