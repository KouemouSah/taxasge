/**
 * "Pagos a revisar" (phase F1) — treasury.view_reconciliation to read,
 * treasury.reconcile to decide (checked by the API).
 */

'use client';

import Link from 'next/link';
import { ArrowLeft } from 'lucide-react';
import { useLocale, useTranslations } from 'next-intl';
import { GatewayReviewQueue } from '@/modules/treasury/components/GatewayReviewQueue';

export default function GatewayReviewPage() {
  const t = useTranslations('treasuryCollection');
  const locale = useLocale();
  return (
    <div className="dashboard-full-bleed flex h-[calc(100vh-4rem)] flex-col gap-3 px-4 pb-4 pt-4 md:px-6">
      <header className="flex shrink-0 flex-wrap items-center justify-between gap-2">
        <div>
          <h1 className="text-lg font-semibold">{t('pages.review.title')}</h1>
          <p className="text-xs text-muted-foreground">{t('pages.review.subtitle')}</p>
        </div>
        <Link
          href={`/${locale}/dashboard/agent/treasury/reconciliation`}
          className="inline-flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground"
        >
          <ArrowLeft className="h-3.5 w-3.5" aria-hidden /> {t('pages.review.back')}
        </Link>
      </header>
      <div className="min-h-0 flex-1">
        <GatewayReviewQueue />
      </div>
    </div>
  );
}
