/**
 * Shortcut to "Pagos a revisar" with the number of open gateway reviews
 * (phase F1). Hidden when the caller cannot read the queue (403) and quiet
 * when the queue is empty.
 */

'use client';

import Link from 'next/link';
import { ShieldAlert } from 'lucide-react';
import { useLocale, useTranslations } from 'next-intl';
import { useOpenReviewCount } from '../hooks/useCollection';

export function GatewayReviewLink({ className = '' }: { className?: string }) {
  const t = useTranslations('treasuryCollection');
  const locale = useLocale();
  const { data: count, isError } = useOpenReviewCount();
  if (isError || count === undefined) return null;
  const pending = count > 0;
  return (
    <Link
      href={`/${locale}/dashboard/agent/treasury/reconciliation/review`}
      className={`inline-flex items-center gap-1.5 rounded-md border px-2.5 py-1.5 text-xs font-medium ${
        pending ? 'border-destructive bg-destructive text-destructive-foreground' : 'text-muted-foreground'
      } ${className}`}
    >
      <ShieldAlert className="h-4 w-4" aria-hidden />
      {t('review.linkLabel', { n: count })}
    </Link>
  );
}
