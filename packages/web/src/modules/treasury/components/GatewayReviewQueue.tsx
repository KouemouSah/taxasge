/**
 * "Pagos a revisar" (F1): gateway events the system refused to apply alone
 * (amount / currency mismatch, late payment, unknown reference). The
 * supervisor decides — apply (late payment only), refund required, or link
 * to a completed payment — always with a written justification.
 */

'use client';

import { useState } from 'react';
import { useForm } from 'react-hook-form';
import { zodResolver } from '@hookform/resolvers/zod';
import { z } from 'zod';
import { useLocale, useTranslations } from 'next-intl';
import { Loader2, ShieldAlert } from 'lucide-react';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Textarea } from '@/components/ui/textarea';
import { RadioGroup, RadioGroupItem } from '@/components/ui/radio-group';
import { Form, FormControl, FormDescription, FormField, FormItem, FormLabel, FormMessage } from '@/components/ui/form';
import { useGatewayReviews, useResolveReview } from '../hooks/useCollection';
import type { GatewayReviewItem, ReviewResolution } from '../types/collection';
import { REVIEW_MIN_NOTE, allowedResolutions, amountGap } from '../utils/collection';
import { CashLoadError } from './CashLoadError';

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

function useMoney() {
  const locale = useLocale();
  return (v: number | null, currency?: string | null) =>
    v == null ? '—' : `${new Intl.NumberFormat(locale, { maximumFractionDigits: 2 }).format(v)} ${currency || 'XAF'}`;
}

function ResolveForm({ item }: { item: GatewayReviewItem }) {
  const t = useTranslations('treasuryCollection');
  const resolve = useResolveReview();
  const options = allowedResolutions(item);
  const schema = z
    .object({
      resolution: z.enum(['apply', 'refund_required', 'link']),
      note: z.string().trim().min(REVIEW_MIN_NOTE, t('review.noteMin', { min: REVIEW_MIN_NOTE })).max(1000),
      payment_id: z.string().trim(),
    })
    .refine((v) => v.resolution !== 'link' || UUID_RE.test(v.payment_id), {
      message: t('review.paymentIdRequired'),
      path: ['payment_id'],
    });
  const form = useForm<z.input<typeof schema>, unknown, z.output<typeof schema>>({
    resolver: zodResolver(schema),
    defaultValues: { resolution: options[0] ?? 'refund_required', note: '', payment_id: '' },
  });
  const resolution = form.watch('resolution');

  if (options.length === 0) return null;
  return (
    <Form {...form}>
      <form
        className="space-y-3"
        onSubmit={form.handleSubmit((v) =>
          resolve.mutate({
            id: item.id,
            input: {
              resolution: v.resolution as ReviewResolution,
              note: v.note.trim(),
              ...(v.resolution === 'link' ? { payment_id: v.payment_id.trim() } : {}),
            },
          }),
        )}
      >
        <FormField
          control={form.control}
          name="resolution"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs font-semibold">{t('review.decision')}</FormLabel>
              <FormControl>
                <RadioGroup value={field.value} onValueChange={field.onChange} className="gap-1.5">
                  {options.map((o) => (
                    <label key={o} className="flex items-start gap-2 rounded-md border p-2 text-xs">
                      <RadioGroupItem value={o} className="mt-0.5" />
                      <span>
                        <span className="font-medium">{t(`review.resolution.${o}`)}</span>
                        <span className="block text-[11px] text-muted-foreground">{t(`review.resolutionHint.${o}`)}</span>
                      </span>
                    </label>
                  ))}
                </RadioGroup>
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        {resolution === 'link' && (
          <FormField
            control={form.control}
            name="payment_id"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="text-xs">{t('review.paymentId')}</FormLabel>
                <FormDescription className="text-[11px]">{t('review.paymentIdHint')}</FormDescription>
                <FormControl>
                  <Input autoComplete="off" maxLength={36} {...field} />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
        )}
        <FormField
          control={form.control}
          name="note"
          render={({ field }) => (
            <FormItem>
              <FormLabel className="text-xs">{t('review.note')}</FormLabel>
              <FormControl>
                <Textarea rows={3} maxLength={1000} {...field} />
              </FormControl>
              <FormMessage />
            </FormItem>
          )}
        />
        <Button type="submit" size="sm" disabled={resolve.isPending}>
          {resolve.isPending && <Loader2 className="mr-1 h-4 w-4 animate-spin" aria-hidden />}
          {t('review.confirm')}
        </Button>
      </form>
    </Form>
  );
}

function Detail({ item }: { item: GatewayReviewItem }) {
  const t = useTranslations('treasuryCollection');
  const money = useMoney();
  const gap = amountGap(item);
  const rows: Array<[string, string]> = [
    [t('review.provider'), `${item.provider} · ${item.provider_reference}`],
    [t('review.reference'), item.payment_reference || item.merchant_reference || '—'],
    [t('review.payer'), item.payer_name || '—'],
    [t('review.received'), money(item.amount, item.currency)],
    [t('review.expected'), money(item.expected_amount, item.expected_currency)],
    [t('review.paymentStatus'), item.payment_status || '—'],
    [t('review.at'), new Date(item.created_at).toLocaleString()],
  ];
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant="destructive">{t(`review.reason.${item.review_reason}`)}</Badge>
        {gap != null && gap !== 0 && (
          <span className="text-xs text-destructive">{t('review.gap', { gap: money(gap, item.currency) })}</span>
        )}
      </div>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
        {rows.map(([k, v]) => (
          <div key={k} className="contents">
            <dt className="text-muted-foreground">{k}</dt>
            <dd className="font-medium">{v}</dd>
          </div>
        ))}
      </dl>
      {item.detail && <p className="rounded bg-muted p-2 text-[11px]">{item.detail}</p>}
      {item.resolved_at ? (
        <p className="text-xs">
          {t('review.resolvedBy', {
            who: item.resolved_by_name || '—',
            decision: item.resolution ? t(`review.resolution.${item.resolution}`) : '—',
          })}
          {item.resolution_note && <span className="block text-muted-foreground">{item.resolution_note}</span>}
        </p>
      ) : (
        <ResolveForm key={item.id} item={item} />
      )}
    </div>
  );
}

export function GatewayReviewQueue() {
  const t = useTranslations('treasuryCollection');
  const money = useMoney();
  const [openOnly, setOpenOnly] = useState(true);
  const [page, setPage] = useState(1);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const { data, isLoading, error, refetch } = useGatewayReviews(openOnly, page);
  const items = data?.items ?? [];
  const selected = items.find((i) => i.id === selectedId) ?? items[0] ?? null;
  const pages = data ? Math.max(1, Math.ceil(data.total / data.page_size)) : 1;

  return (
    <div className="grid h-full min-h-0 gap-3 lg:grid-cols-[minmax(0,2fr)_minmax(0,3fr)]">
      <section className="flex min-h-0 flex-col rounded-lg border">
        <header className="flex items-center justify-between gap-2 border-b px-3 py-2">
          <h2 className="flex items-center gap-1.5 text-sm font-semibold">
            <ShieldAlert className="h-4 w-4" aria-hidden /> {t('review.queue', { n: data?.total ?? 0 })}
          </h2>
          <div className="inline-flex rounded-md border p-0.5" role="group" aria-label={t('review.filter')}>
            {[true, false].map((v) => (
              <button
                key={String(v)}
                type="button"
                aria-pressed={openOnly === v}
                onClick={() => {
                  setOpenOnly(v);
                  setPage(1);
                }}
                className={`rounded px-2 py-0.5 text-[11px] ${openOnly === v ? 'bg-primary text-primary-foreground' : 'text-muted-foreground'}`}
              >
                {t(v ? 'review.open' : 'review.all')}
              </button>
            ))}
          </div>
        </header>
        <div className="min-h-0 flex-1 overflow-auto">
          {isLoading ? (
            <div className="flex h-full items-center justify-center">
              <Loader2 className="h-5 w-5 animate-spin text-muted-foreground" aria-label={t('common.loading')} />
            </div>
          ) : error ? (
            <CashLoadError error={error} onRetry={() => refetch()} />
          ) : items.length === 0 ? (
            <p className="p-4 text-center text-xs text-muted-foreground">{t('review.empty')}</p>
          ) : (
            <ul>
              {items.map((i) => (
                <li key={i.id}>
                  <button
                    type="button"
                    onClick={() => setSelectedId(i.id)}
                    aria-current={selected?.id === i.id ? 'true' : undefined}
                    className={`flex w-full flex-col gap-0.5 border-b px-3 py-2 text-left text-xs ${selected?.id === i.id ? 'bg-muted' : ''}`}
                  >
                    <span className="flex items-center justify-between gap-2">
                      <span className="font-medium">{i.payment_reference || i.merchant_reference || i.provider_reference}</span>
                      <span>{money(i.amount, i.currency)}</span>
                    </span>
                    <span className="flex items-center justify-between gap-2 text-[11px] text-muted-foreground">
                      <span>{t(`review.reason.${i.review_reason}`)}</span>
                      <span>{i.resolved_at ? t('review.resolved') : new Date(i.created_at).toLocaleDateString()}</span>
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
        {pages > 1 && (
          <footer className="flex items-center justify-between border-t px-3 py-1.5 text-[11px]">
            <Button size="sm" variant="ghost" disabled={page <= 1} onClick={() => setPage((p) => p - 1)}>
              {t('common.previous')}
            </Button>
            <span>{t('common.page', { page, pages })}</span>
            <Button size="sm" variant="ghost" disabled={page >= pages} onClick={() => setPage((p) => p + 1)}>
              {t('common.next')}
            </Button>
          </footer>
        )}
      </section>
      <section className="min-h-0 overflow-auto rounded-lg border p-3">
        {selected ? <Detail item={selected} /> : <p className="text-xs text-muted-foreground">{t('review.select')}</p>}
      </section>
    </div>
  );
}
